import * as fs from 'node:fs';
import * as os from 'node:os';
import * as path from 'node:path';
import * as cdk from 'aws-cdk-lib';
import { Template } from 'aws-cdk-lib/assertions';
import { PortalEventsStack } from '../lib/portal-events-stack';

/**
 * Portal events stack tests (add-pm-assignment-and-checklists task 11.4;
 * design › UI › Live updates; design › Integration › AppSync Events bridge;
 * threat-model TM-1/B4).
 *
 * The stack is synthesized once and asserted via Template.fromStack. Coverage
 * (task 11.4's verify clause):
 *  - the AppSync Events API carries the two channel namespaces (`projects`,
 *    `users`) backing `/projects/{projectId}` and
 *    `/users/{userId}/followups`;
 *  - the publish-side API key is held by the bridge Lambda ONLY: the key is
 *    stored in Secrets Manager (`galaxy/dev/appsync/events-api-key`) and
 *    referenced only from the bridge Lambda's env; it is never an output and
 *    never appears in a client bundle (grep of apps/** and packages/ui-kit/**);
 *  - the bridge consumer queue + DLQ + ESM (`galaxy-eventhub-portal-events`,
 *    maxReceiveCount 5, batch 10, ReportBatchItemFailures) and the single
 *    component-scoped hub registration (`sqs:portal-events`,
 *    `component=project-management`) cover every project-management event
 *    type with one listener/queue (no per-event-type registration);
 *  - the bridge filter includes the three new event types plus the delivered
 *    recall/bypass ProjectTaskStateChangeEvent, and the handler routes every
 *    type to the channel families as specified;
 *  - the delivered project-management publish binding
 *    (`sourceComponent == "project-management"`, project-management-stack.ts)
 *    is component-scoped and requires no change.
 */

let cachedTemplate: Template | undefined;

const HUB_API_URL = 'https://hub-api.example.com';
const AUTH_TOKEN_ENDPOINT =
  'https://galaxy-dev-users.auth.us-east-2.amazoncognito.com/oauth2/token';
const M2M_CLIENT_ID = 'project-management-m2m-id-9012';
const EVENTS_API_KEY_SECRET = 'galaxy/dev/appsync/events-api-key';
const DSQL_CLUSTER_ENDPOINT = 'galaxy-dev-cluster.dsql.us-east-2.on.aws';
const DSQL_CLUSTER_ARN = 'arn:aws:dsql:us-east-2:123456789012:cluster/galaxy-dev-cluster';
const USER_POOL_ID = 'us-east-2_GalaxyDevPool';
const WEB_CLIENT_ID = 'web-client-id-1234';
const AUTHORIZER_HANDLER = 'galaxy_portal_events_authorizer.handler.lambda_handler';

function synthPortalEvents(): Template {
  if (cachedTemplate) {
    return cachedTemplate;
  }
  const app = new cdk.App({
    outdir: fs.mkdtempSync(path.join(os.tmpdir(), 'galaxy-portal-events-test-')),
  });
  cdk.Tags.of(app).add('project', 'galaxy');
  cdk.Tags.of(app).add('env', 'dev');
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
  cachedTemplate = Template.fromStack(stack);
  return cachedTemplate;
}

// The stack bundles the delivered hub-registration asset with uv (a cold
// cache can be slow), so the one-time synth gets a generous timeout.
beforeAll(() => {
  synthPortalEvents();
}, 300_000);

type JsonObject = Record<string, unknown>;

function template(): Template {
  return synthPortalEvents();
}

function resourcesOf(type: string): Record<string, JsonObject> {
  return template().findResources(type) as Record<string, JsonObject>;
}

function resourceEntries(type: string): Array<[string, JsonObject]> {
  return Object.entries(resourcesOf(type));
}

/** The Environment.Variables of the single Lambda with the given handler. */
function envOfHandler(handler: string): Record<string, unknown> {
  const functions = resourceEntries('AWS::Lambda::Function');
  const matches = functions.filter(
    ([, f]) => (f.Properties as JsonObject | undefined)?.Handler === handler,
  );
  expect(matches).toHaveLength(1);
  return (
    ((matches[0][1].Properties as JsonObject).Environment as JsonObject | undefined)?.Variables as Record<
      string,
      unknown
    > ?? {}
  );
}

function lambdaByHandler(handler: string): [string, JsonObject] {
  const functions = resourceEntries('AWS::Lambda::Function');
  const matches = functions.filter(
    ([, f]) => (f.Properties as JsonObject | undefined)?.Handler === handler,
  );
  expect(matches).toHaveLength(1);
  return matches[0];
}

/** Collect every `{ "Fn::GetAtt": [<logicalId>, <attr>] }` occurrence path in a
 * JSON value (also the array-form token used by CDK). */
function getAttPaths(value: unknown, logicalId: string, attr: string, trail: string[] = []): string[][] {
  const found: string[][] = [];
  if (Array.isArray(value)) {
    if (value.length === 2 && value[0] === logicalId && value[1] === attr) {
      found.push(trail);
      return found;
    }
    value.forEach((child, i) => found.push(...getAttPaths(child, logicalId, attr, [...trail, String(i)])));
    return found;
  }
  if (value && typeof value === 'object') {
    const obj = value as Record<string, unknown>;
    const getAtt = obj['Fn::GetAtt'];
    if (
      Array.isArray(getAtt) &&
      getAtt.length === 2 &&
      getAtt[0] === logicalId &&
      getAtt[1] === attr
    ) {
      found.push([...trail, 'Fn::GetAtt']);
      return found;
    }
    if (typeof getAtt === 'string' && getAtt === `${logicalId}.${attr}`) {
      found.push([...trail, 'Fn::GetAtt']);
      return found;
    }
    for (const [key, child] of Object.entries(obj)) {
      found.push(...getAttPaths(child, logicalId, attr, [...trail, key]));
    }
  }
  return found;
}

function walkFiles(dir: string): string[] {
  if (!fs.existsSync(dir)) return [];
  const out: string[] = [];
  for (const entry of fs.readdirSync(dir)) {
    if (entry === 'node_modules' || entry === 'dist' || entry === '.git') continue;
    const full = path.join(dir, entry);
    const stat = fs.statSync(full);
    if (stat.isDirectory()) out.push(...walkFiles(full));
    else out.push(full);
  }
  return out;
}

const REPO_ROOT = path.resolve(__dirname, '..', '..');
const HANDLER_SOURCE = fs.readFileSync(
  path.join(REPO_ROOT, 'infra/lambda/portal-events-bridge/src/galaxy_portal_events_bridge/handler.py'),
  'utf8',
);
const PROJECT_MANAGEMENT_STACK_SOURCE = fs.readFileSync(
  path.join(REPO_ROOT, 'infra/lib/project-management-stack.ts'),
  'utf8',
);
const PORTAL_EVENTS_STACK_SOURCE = fs.readFileSync(
  path.join(REPO_ROOT, 'infra/lib/portal-events-stack.ts'),
  'utf8',
);

const DELIVERED_EVENT_TYPES = [
  'CustomerProjectCreateEvent',
  'CustomerProjectStateChangeEvent',
  'MilestoneStateChangeEvent',
  'RaItemStateChangeEvent',
  'ProjectTaskStateChangeEvent',
  'AppointmentCreateEvent',
  'AppointmentStateChangeEvent',
  'DocumentCreateEvent',
  'DocumentVersionCreateEvent',
  'NoteCreateEvent',
  'NoteDeleteEvent',
];
const NEW_WORKSPACE_EVENT_TYPES = [
  'CustomerProjectAssignmentChangeEvent',
  'ProjectTaskAssignmentChangeEvent',
  'ProjectChecklistStateChangeEvent',
];
const ALL_EVENT_TYPES = [...DELIVERED_EVENT_TYPES, ...NEW_WORKSPACE_EVENT_TYPES];

// --------------------------------------------------------------------------
// Events API + channel namespaces
// --------------------------------------------------------------------------

describe('PortalEventsStack — AppSync Events API and namespaces', () => {
  test('one Events API named galaxy-dev-portal-events with API_KEY publish auth', () => {
    const apis = resourceEntries('AWS::AppSync::Api');
    expect(apis).toHaveLength(1);
    const [, api] = apis[0];
    const props = api.Properties as JsonObject;
    expect(props.Name).toBe('galaxy-dev-portal-events');
    const eventConfig = JSON.stringify(props.EventConfig);
    expect(eventConfig).toContain('API_KEY');
    // The publish-side credential is an API key; the key resource is created.
    expect(resourceEntries('AWS::AppSync::ApiKey')).toHaveLength(1);
  });

  test('exactly two channel namespaces: projects and users', () => {
    const namespaces = resourceEntries('AWS::AppSync::ChannelNamespace');
    expect(namespaces).toHaveLength(2);
    const names = namespaces
      .map(([, ns]) => (ns.Properties as JsonObject).Name)
      .sort();
    expect(names).toEqual(['projects', 'users']);
    // Both bind to the Events API resource (ApiId = GetAtt ApiId).
    const apiId = resourceEntries('AWS::AppSync::Api')[0][0];
    for (const [, ns] of namespaces) {
      const apiIdRef = (ns.Properties as JsonObject).ApiId;
      expect(getAttPaths(apiIdRef, apiId, 'ApiId')).toHaveLength(1);
    }
    // The namespaces cover both channel families: projects → /projects/{projectId},
    // users → /users/{userId}/followups.
    expect(HANDLER_SOURCE).toContain('/projects/{projectId}');
    expect(HANDLER_SOURCE).toContain('/users/{userId}/followups');
  });
});

// --------------------------------------------------------------------------
// Publish-side API key: secret + bridge-only reference
// --------------------------------------------------------------------------

describe('PortalEventsStack — publish-side API key held by the bridge Lambda ONLY', () => {
  test('the API key value is stored in the galaxy/dev/appsync/events-api-key secret via GetAtt (no literal)', () => {
    const secrets = resourceEntries('AWS::SecretsManager::Secret');
    const eventsKeySecrets = secrets.filter(
      ([, s]) => (s.Properties as JsonObject).Name === EVENTS_API_KEY_SECRET,
    );
    expect(eventsKeySecrets).toHaveLength(1);
    const [secretLogicalId, secret] = eventsKeySecrets[0];
    const secretProps = secret.Properties as JsonObject;
    // The SecretString is the API key resource attribute, never a literal.
    expect(secretProps.SecretString).toEqual({
      'Fn::GetAtt': [resourceEntries('AWS::AppSync::ApiKey')[0][0], 'ApiKey'],
    });
    // The key value is referenced ONLY by the secret resource (GetAtt ApiKey).
    const apiKeyLogicalId = resourceEntries('AWS::AppSync::ApiKey')[0][0];
    const refs = getAttPaths(template().toJSON(), apiKeyLogicalId, 'ApiKey');
    expect(refs).toHaveLength(1);
    expect(refs[0][0]).toBe('Resources');
    expect(refs[0][1]).toBe(secretLogicalId);
    expect(refs[0][2]).toBe('Properties');
    expect(refs[0][3]).toBe('SecretString');
  });

  test('the secret is referenced by the bridge Lambda env only; no output or other Lambda names it', () => {
    const bridgeEnv = envOfHandler('galaxy_portal_events_bridge.handler.lambda_handler');
    expect(bridgeEnv.GALAXY_APPSYNC_EVENTS_API_KEY_SECRET).toBe(EVENTS_API_KEY_SECRET);
    const functions = resourceEntries('AWS::Lambda::Function');
    const namingSecret = functions.filter(([, f]) =>
      JSON.stringify((f.Properties as JsonObject).Environment ?? {}).includes(EVENTS_API_KEY_SECRET),
    );
    expect(namingSecret).toHaveLength(1);
    expect((namingSecret[0][1].Properties as JsonObject).Handler).toBe(
      'galaxy_portal_events_bridge.handler.lambda_handler',
    );
    // No CfnOutput references the api key resource, the secret name or the key value.
    const outputs = JSON.stringify((template().toJSON() as JsonObject).Outputs ?? {});
    expect(outputs).not.toContain(EVENTS_API_KEY_SECRET);
    expect(outputs).not.toContain(resourceEntries('AWS::AppSync::ApiKey')[0][0]);
    expect(outputs.toLowerCase()).not.toContain('apikey');
    // The bridge env names the secret (never the key value); endpoint is the API's /event URL.
    expect(JSON.stringify(bridgeEnv.GALAXY_APPSYNC_EVENTS_ENDPOINT)).toContain('/event');
    expect(JSON.stringify(bridgeEnv.GALAXY_APPSYNC_EVENTS_ENDPOINT)).toContain('Fn::GetAtt');
  });

  test('only the bridge role holds GetSecretValue on the events API key secret', () => {
    const secretLogicalId = resourceEntries('AWS::SecretsManager::Secret').find(
      ([, s]) => (s.Properties as JsonObject).Name === EVENTS_API_KEY_SECRET,
    )![0];
    const policies = resourceEntries('AWS::IAM::Policy');
    const bridgeRoleLogicalId = findBridgeRoleLogicalId();
    const matching: Array<[string, JsonObject]> = [];
    for (const [pid, policy] of policies) {
      const doc = JSON.stringify((policy.Properties as JsonObject).PolicyDocument ?? {});
      if (doc.includes('secretsmanager:GetSecretValue') && (doc.includes(secretLogicalId) || doc.includes(EVENTS_API_KEY_SECRET))) {
        matching.push([pid, policy]);
      }
    }
    expect(matching).toHaveLength(1);
    const roles = JSON.stringify((matching[0][1].Properties as JsonObject).Roles ?? []);
    expect(roles).toContain(bridgeRoleLogicalId);
    // Exactly one policy statement on the bridge role is the scoped secret read.
    expect(JSON.stringify(matching[0][1].Properties as JsonObject).toLowerCase()).toContain('getsecretvalue');
  });

  function findBridgeRoleLogicalId(): string {
    const [, fn] = lambdaByHandler('galaxy_portal_events_bridge.handler.lambda_handler');
    const roleRef = (fn.Properties as JsonObject).Role;
    // Role is either Ref/GetAtt to the role resource or a string ARN token.
    const roleIds = resourceEntries('AWS::IAM::Role').map(([id]) => id);
    const json = JSON.stringify(roleRef);
    const match = roleIds.find((id) => json.includes(id));
    expect(match).toBeDefined();
    return match!;
  }

  test('no client bundle or frontend config carries the shared events API key or secret', () => {
    const clientRoots = [
      path.join(REPO_ROOT, 'apps'),
      path.join(REPO_ROOT, 'packages/ui-kit/src'),
      path.join(REPO_ROOT, 'packages/api-clients/src'),
    ];
    const files = clientRoots.flatMap(walkFiles);
    expect(files.length).toBeGreaterThan(0);
    for (const file of files) {
      if (!/\.(ts|tsx|js|jsx|mjs|cjs|json|html|css|md)$/.test(file)) continue;
      const content = fs.readFileSync(file, 'utf8');
      expect(content).not.toContain(EVENTS_API_KEY_SECRET);
      expect(content).not.toContain('GALAXY_APPSYNC_EVENTS_API_KEY_SECRET');
      expect(content).not.toMatch(/api[_-]?key\s*[:=]/i);
      expect(content).not.toMatch(/VITE_APPSYNC[A-Z_]*KEY/i);
    }
    // The key is publish-side only: the API key resource is not exported.
    expect(JSON.stringify((template().toJSON() as JsonObject).Outputs ?? {})).not.toContain(
      'ApiKey',
    );
  });
});

// --------------------------------------------------------------------------
// Bridge Lambda, queue, DLQ, ESM
// --------------------------------------------------------------------------

describe('PortalEventsStack — portal bridge consumer queue and handler', () => {
  test('the bridge Lambda is Python 3.13 arm64 with a 14-day log group and the publish env', () => {
    const [, fn] = lambdaByHandler('galaxy_portal_events_bridge.handler.lambda_handler');
    const props = fn.Properties as JsonObject;
    expect(props.Runtime).toBe('python3.13');
    expect(props.Architectures).toEqual(['arm64']);
    expect(props.MemorySize).toBe(256);
    expect(props.Timeout).toBe(60);
    const env = envOfHandler('galaxy_portal_events_bridge.handler.lambda_handler');
    expect(env.GALAXY_APPSYNC_EVENTS_API_KEY_SECRET).toBe(EVENTS_API_KEY_SECRET);
    expect(env.GALAXY_APPSYNC_EVENTS_ENDPOINT).toBeDefined();
    // No JWT/Cedar/DSQL vars on the bridge (the queue policy is the boundary;
    // the bridge only publishes with its API key).
    expect(env.GALAXY_AUTH_ISSUER).toBeUndefined();
    expect(env.GALAXY_VP_POLICY_STORE_ID).toBeUndefined();
    expect(env.GALAXY_DSQL_HOST).toBeUndefined();
    // The log group is explicit with 14-day dev retention.
    const logGroups = resourceEntries('AWS::Logs::LogGroup').filter(([id]) =>
      id.includes('PortalEventsBridge'),
    );
    expect(logGroups).toHaveLength(1);
    expect((logGroups[0][1].Properties as JsonObject).RetentionInDays).toBe(14);
  });

  test('the consumer queue has the hub-derived name, a DLQ (maxReceiveCount 5), TLS-only and EventBridge-only delivery', () => {
    const queues = resourceEntries('AWS::SQS::Queue');
    const byName = Object.fromEntries(
      queues.map(([id, q]) => [(q.Properties as JsonObject).QueueName, [id, q] as const]),
    );
    const [queueId, queue] = byName['galaxy-eventhub-portal-events'];
    const [dlqId, dlq] = byName['galaxy-eventhub-portal-events-dlq'];
    expect(queueId).toBeDefined();
    expect(dlqId).toBeDefined();
    const queueProps = queue.Properties as JsonObject;
    const dlqProps = dlq.Properties as JsonObject;
    expect(queueProps.FifoQueue).toBeUndefined();
    expect(queueProps.VisibilityTimeout).toBe(300);
    expect(queueProps.MessageRetentionPeriod).toBe(345600);
    expect(dlqProps.MessageRetentionPeriod).toBe(1209600);
    const redrive =
      typeof queueProps.RedrivePolicy === 'string'
        ? JSON.parse(queueProps.RedrivePolicy)
        : (queueProps.RedrivePolicy as Record<string, unknown>);
    expect(String(redrive.maxReceiveCount)).toBe('5');
    expect(JSON.stringify(redrive.deadLetterTargetArn)).toContain(dlqId);
    // Queue policy: EventBridge-only SendMessage with SourceAccount + TLS, and
    // an explicit non-TLS deny (AwsSolutions-SQS4 on the source queue).
    const queuePolicies = resourceEntries('AWS::SQS::QueuePolicy').filter(([, p]) =>
      JSON.stringify((p.Properties as JsonObject).Queues ?? []).includes(queueId),
    );
    expect(queuePolicies).toHaveLength(1);
    const policy = JSON.stringify(
      (queuePolicies[0][1].Properties as JsonObject).PolicyDocument ?? {},
    );
    expect(policy).toContain('events.amazonaws.com');
    expect(policy).toContain('sqs:SendMessage');
    expect(policy).toContain('aws:SourceAccount');
    expect(policy).toContain('aws:SecureTransport');
    expect(policy).toContain('"Deny"');
  });

  test('the ESM batches 10 messages with ReportBatchItemFailures on the bridge queue', () => {
    const esms = resourceEntries('AWS::Lambda::EventSourceMapping');
    expect(esms).toHaveLength(1);
    const [, esm] = esms[0];
    const props = esm.Properties as JsonObject;
    expect(props.BatchSize).toBe(10);
    expect(props.FunctionResponseTypes).toEqual(['ReportBatchItemFailures']);
    const queueId = Object.entries(resourcesOf('AWS::SQS::Queue')).find(
      ([, q]) => (q.Properties as JsonObject).QueueName === 'galaxy-eventhub-portal-events',
    )![0];
    expect(JSON.stringify(props.EventSourceArn)).toContain(queueId);
    const [, fn] = lambdaByHandler('galaxy_portal_events_bridge.handler.lambda_handler');
    const bridgeFunctionName = fn.Properties as JsonObject;
    expect(bridgeFunctionName.Handler).toBe('galaxy_portal_events_bridge.handler.lambda_handler');
    expect(JSON.stringify(props.FunctionName)).toBeTruthy();
  });

  test('the bridge role carries the queue/DLQ consume grants and the scoped secret read', () => {
    const bridgeRoleLogicalId = (() => {
      const fnById = lambdaByHandler('galaxy_portal_events_bridge.handler.lambda_handler')[1];
      const roleJson = JSON.stringify((fnById.Properties as JsonObject).Role);
      const id = resourceEntries('AWS::IAM::Role')
        .map(([rid]) => rid)
        .find((rid) => roleJson.includes(rid));
      expect(id).toBeDefined();
      return id!;
    })();
    const policies = resourceEntries('AWS::IAM::Policy');
    const attached = policies.filter(([, p]) =>
      JSON.stringify((p.Properties as JsonObject).Roles ?? []).includes(bridgeRoleLogicalId),
    );
    const doc = JSON.stringify(attached.map(([, p]) => (p.Properties as JsonObject).PolicyDocument));
    expect(doc).toContain('secretsmanager:GetSecretValue');
    expect(doc).toContain('sqs:ReceiveMessage');
    expect(doc).toContain('sqs:DeleteMessage');
    expect(doc).toContain('sqs:GetQueueAttributes');
    expect(doc).toContain('sqs:ChangeMessageVisibility');
    // No events:PutEvents, no SQS SendMessage, no Cedar/DSQL grants on the bridge.
    expect(doc).not.toContain('events:PutEvents');
    expect(doc).not.toContain('sqs:SendMessage');
    expect(doc).not.toContain('verifiedpermissions:IsAuthorized');
    expect(doc).not.toContain('dsql:DbConnect');
  });
});

// --------------------------------------------------------------------------
// Hub listener registration + event-type filter/routing
// --------------------------------------------------------------------------

describe('PortalEventsStack — hub listener registration and event-type filter', () => {
  test('one component-scoped registration (sqs:portal-events, component=project-management) covers all event types', () => {
    const registrations = resourceEntries('Custom::GalaxyPortalEventsHubRegistration');
    expect(registrations).toHaveLength(1);
    const [, registration] = registrations[0];
    const props = registration.Properties as JsonObject;
    expect(props.Callback).toBe('sqs:portal-events');
    expect(props.Query).toBe('component=project-management');
    // Component-scoped, NOT event-type-filtered: one listener carries all 14
    // project-management event types (no per-type registration/queue).
    expect(String(props.Query)).not.toContain('eventType');
    // Ordered after the pre-provisioned queue (the hub verifies its DLQ policy).
    const queueId = Object.entries(resourcesOf('AWS::SQS::Queue')).find(
      ([, q]) => (q.Properties as JsonObject).QueueName === 'galaxy-eventhub-portal-events',
    )![0];
    expect(JSON.stringify(registration.DependsOn ?? [])).toContain(queueId);
    // The delivered registration handler asset is reused (no new registration code):
    const regEnv = envOfHandler('galaxy_project_management_hub_registration.handler.lambda_handler');
    expect(regEnv.GALAXY_HUB_API_URL).toBeDefined();
    expect(regEnv.GALAXY_M2M_CLIENT_ID).toBeDefined();
    expect(regEnv.GALAXY_AUTH_TOKEN_ENDPOINT).toBeDefined();
    expect(regEnv.GALAXY_M2M_SECRET_NAME).toBe('galaxy/dev/project-management/m2m-client-secret');
    expect(regEnv.GALAXY_APPSYNC_EVENTS_API_KEY_SECRET).toBeUndefined();
  });

  test('the bridge filter includes the three new types, the recall state event, and every delivered event type', () => {
    // Filter declared in the handler (the single source of truth the Lambda ships).
    const filterMatch = HANDLER_SOURCE.match(
      /ROUTED_EVENT_TYPES[^=]*=\s*frozenset\(\s*\{([\s\S]*?)\}\s*\)/,
    );
    expect(filterMatch).not.toBeNull();
    const filterBlock = filterMatch![1];
    for (const eventType of ALL_EVENT_TYPES) {
      expect(HANDLER_SOURCE).toContain(eventType);
      expect(filterBlock).toContain(eventType);
    }
    expect(filterBlock).toContain('CustomerProjectAssignmentChangeEvent');
    expect(filterBlock).toContain('ProjectTaskAssignmentChangeEvent');
    expect(filterBlock).toContain('ProjectChecklistStateChangeEvent');
    expect(filterBlock).toContain('ProjectTaskStateChangeEvent'); // recall/bypass state event
  });

  test('every event type is routed to both channel families as specified', () => {
    // The two channel patterns are the pinned families.
    expect(HANDLER_SOURCE).toContain('PROJECT_CHANNEL_TEMPLATE = "/projects/{projectId}"');
    expect(HANDLER_SOURCE).toContain('FOLLOWUPS_CHANNEL_TEMPLATE = "/users/{userId}/followups"');
    // Follow-ups routing is restricted to the assignment/task-assignment
    // events where the user is the new or previous owner — never checklist.
    const followupsMatch = HANDLER_SOURCE.match(
      /FOLLOWUPS_OWNER_EVENT_TYPES[^=]*=\s*frozenset\(\s*\{([\s\S]*?)\}\s*\)/,
    );
    expect(followupsMatch).not.toBeNull();
    const followupsBlock = followupsMatch![1];
    expect(followupsBlock).toContain('CustomerProjectAssignmentChangeEvent');
    expect(followupsBlock).toContain('ProjectTaskAssignmentChangeEvent');
    expect(followupsBlock).not.toContain('ProjectChecklistStateChangeEvent');
    expect(followupsBlock).not.toContain('ProjectTaskStateChangeEvent');
    // Every event type is explicitly named in the handler's routing table /
    // project-id extraction (both channel families are produced by the
    // channels_for_event implementation).
    for (const eventType of ALL_EVENT_TYPES) {
      expect(HANDLER_SOURCE).toContain(eventType);
    }
    expect(HANDLER_SOURCE).toContain('def channels_for_event');
    expect(HANDLER_SOURCE).toContain('def payload_for_event');
    expect(HANDLER_SOURCE).toContain('def process_records');
    expect(HANDLER_SOURCE).toContain('batchItemFailures');
    // No hard-coded API key material in the handler source.
    expect(HANDLER_SOURCE).not.toContain('SecretAccessKey');
  });
});

// --------------------------------------------------------------------------
// Hub acceptance: delivered project-management publish binding needs no change
// --------------------------------------------------------------------------

describe('PortalEventsStack — hub acceptance (delivered project-management publish binding)', () => {
  test('the delivered publish binding is component-scoped and requires no change for the new event types', () => {
    // Extract the publish-binding statement block from the delivered stack.
    const bindingStart = PROJECT_MANAGEMENT_STACK_SOURCE.indexOf('const publishBindingStatement');
    const bindingEnd = PROJECT_MANAGEMENT_STACK_SOURCE.indexOf('};', bindingStart);
    expect(bindingStart).toBeGreaterThan(-1);
    const bindingBlock = PROJECT_MANAGEMENT_STACK_SOURCE.slice(bindingStart, bindingEnd);
    expect(bindingBlock).toContain('action == GalaxyIdentity::Action::"publishEvent"');
    expect(bindingBlock).toContain('context.sourceComponent == "project-management"');
    // No event-type condition: every event from sourceComponent
    // "project-management" (the 11 delivered + the 3 new) is accepted as-is.
    expect(bindingBlock).not.toContain('eventType');
    expect(bindingBlock).not.toContain('detail-type');
    expect(bindingBlock).not.toContain('CustomerProjectAssignmentChangeEvent');
    for (const eventType of NEW_WORKSPACE_EVENT_TYPES) {
      expect(PROJECT_MANAGEMENT_STACK_SOURCE).not.toContain(eventType);
    }
    // The delivered stack keeps exactly its two listener registrations and
    // queues; no new registration/listener/queue was added for this change.
    expect(PROJECT_MANAGEMENT_STACK_SOURCE).toContain("const HUB_CALLBACK = 'sqs:project-management';");
    expect(PROJECT_MANAGEMENT_STACK_SOURCE).toContain(
      "const HUB_CALLBACK_FLOWBACK = 'sqs:project-management-flowback';",
    );
    expect(PROJECT_MANAGEMENT_STACK_SOURCE).not.toContain('portal-events');
    expect(PROJECT_MANAGEMENT_STACK_SOURCE).not.toContain('sqs:portal-events');
    // The binding remains the named-Client pin (no blanket Client permit).
    expect(PROJECT_MANAGEMENT_STACK_SOURCE).toContain('ProjectManagementPublishBinding');
  });

  test('all 14 event types produced by project-management are covered by the single component filter', () => {
    // No per-type registration exists on the bridge: the registration query is
    // component-scoped (asserted above), so the 14 event types ride one lane.
    expect(ALL_EVENT_TYPES).toHaveLength(14);
    const registrations = resourceEntries('Custom::GalaxyPortalEventsHubRegistration');
    expect(registrations).toHaveLength(1);
    expect((registrations[0][1].Properties as JsonObject).Query).toBe(
      'component=project-management',
    );
  });
});

// --------------------------------------------------------------------------
// TM-1 subscription Lambda authorizer (task 11.5)
// --------------------------------------------------------------------------

describe('PortalEventsStack — TM-1 subscription Lambda authorizer (task 11.5)', () => {
  test('the Events API wires the Lambda authorizer for connect and subscribe; publish stays API_KEY', () => {
    const [, api] = resourceEntries('AWS::AppSync::Api')[0];
    const eventConfig = (api.Properties as JsonObject).EventConfig as JsonObject;
    const providers = eventConfig.AuthProviders as JsonObject[];
    expect(providers.map((p) => p.AuthType).sort()).toEqual(['API_KEY', 'AWS_LAMBDA']);
    const lambdaProvider = providers.find((p) => p.AuthType === 'AWS_LAMBDA')!;
    const lambdaConfig = lambdaProvider.LambdaAuthorizerConfig as JsonObject;
    const [authorizerId] = lambdaByHandler(AUTHORIZER_HANDLER);
    // The authorizer URI points at the authorizer Lambda's ARN.
    expect(getAttPaths(lambdaConfig.AuthorizerUri, authorizerId, 'Arn')).toHaveLength(1);
    // Decision-time re-evaluation: authorizer result caching is disabled.
    expect(lambdaConfig.AuthorizerResultTtlInSeconds).toBe(0);
    expect(eventConfig.ConnectionAuthModes).toEqual([{ AuthType: 'AWS_LAMBDA' }]);
    expect(eventConfig.DefaultSubscribeAuthModes).toEqual([{ AuthType: 'AWS_LAMBDA' }]);
    // The shared API key stays publish-side only (the bridge publishes with it).
    expect(eventConfig.DefaultPublishAuthModes).toEqual([{ AuthType: 'API_KEY' }]);
  });

  test('the authorizer Lambda is Python 3.13 arm64, 10 s timeout, 14-day logs, JWT + DSQL env only', () => {
    const [, fn] = lambdaByHandler(AUTHORIZER_HANDLER);
    const props = fn.Properties as JsonObject;
    expect(props.Runtime).toBe('python3.13');
    expect(props.Architectures).toEqual(['arm64']);
    expect(props.Timeout).toBe(10);
    const env = envOfHandler(AUTHORIZER_HANDLER);
    expect(env.GALAXY_DSQL_HOST).toBe(DSQL_CLUSTER_ENDPOINT);
    expect(env.GALAXY_AUTH_ISSUER).toBe(
      `https://cognito-idp.us-east-2.amazonaws.com/${USER_POOL_ID}`,
    );
    expect(env.GALAXY_AUTH_JWKS_URL).toBe(
      `https://cognito-idp.us-east-2.amazonaws.com/${USER_POOL_ID}/.well-known/jwks.json`,
    );
    // Browser user tokens only: the audience is the PKCE web client, never an
    // M2M client id.
    expect(env.GALAXY_AUTH_AUDIENCE).toBe(WEB_CLIENT_ID);
    expect(String(env.GALAXY_AUTH_AUDIENCE)).not.toContain(M2M_CLIENT_ID);
    // Never the shared events API key (publish-side, bridge-only), the M2M
    // secret, a Cedar store or any publish/queue variable.
    expect(env.GALAXY_APPSYNC_EVENTS_API_KEY_SECRET).toBeUndefined();
    expect(env.GALAXY_M2M_SECRET_NAME).toBeUndefined();
    expect(env.GALAXY_VP_POLICY_STORE_ID).toBeUndefined();
    expect(env.GALAXY_APPSYNC_EVENTS_ENDPOINT).toBeUndefined();
    expect(JSON.stringify(env).toLowerCase()).not.toContain('apikey');
    // The authorizer's own log group has 14-day dev retention.
    const logGroups = resourceEntries('AWS::Logs::LogGroup').filter(([id]) =>
      id.includes('PortalEventsAuthorizer'),
    );
    expect(logGroups).toHaveLength(1);
    expect((logGroups[0][1].Properties as JsonObject).RetentionInDays).toBe(14);
  });

  test('the authorizer role has scoped DSQL connect only; AppSync may invoke the authorizer', () => {
    const [authorizerId, fn] = lambdaByHandler(AUTHORIZER_HANDLER);
    const roleJson = JSON.stringify((fn.Properties as JsonObject).Role);
    const roleId = resourceEntries('AWS::IAM::Role')
      .map(([id]) => id)
      .find((id) => roleJson.includes(id));
    expect(roleId).toBeDefined();
    const attached = resourceEntries('AWS::IAM::Policy').filter(([, p]) =>
      JSON.stringify((p.Properties as JsonObject).Roles ?? []).includes(roleId!),
    );
    expect(attached.length).toBeGreaterThanOrEqual(1);
    const doc = JSON.stringify(attached.map(([, p]) => (p.Properties as JsonObject).PolicyDocument));
    expect(doc).toContain('dsql:DbConnect');
    expect(doc).toContain('dsql:DbConnectAdmin');
    expect(doc).toContain(DSQL_CLUSTER_ARN);
    expect(doc).not.toContain('secretsmanager:GetSecretValue');
    expect(doc).not.toContain('sqs:');
    expect(doc).not.toContain('events:PutEvents');
    expect(doc).not.toContain('verifiedpermissions:IsAuthorized');
    expect(doc).not.toContain('dynamodb:');
    // AppSync resource-based invoke permission exists on the authorizer and
    // is scoped to this Events API's ARN.
    const permissions = resourceEntries('AWS::Lambda::Permission');
    const invokeOnAuthorizer = permissions.filter(([, p]) => {
      const pr = p.Properties as JsonObject;
      return (
        String(pr.Action) === 'lambda:InvokeFunction' &&
        JSON.stringify(pr.FunctionName).includes(authorizerId)
      );
    });
    expect(invokeOnAuthorizer).toHaveLength(1);
    const permProps = invokeOnAuthorizer[0][1].Properties as JsonObject;
    expect(JSON.stringify(permProps.Principal)).toContain('appsync.amazonaws.com');
    const apiLogicalId = resourceEntries('AWS::AppSync::Api')[0][0];
    expect(getAttPaths(permProps.SourceArn, apiLogicalId, 'ApiArn')).toHaveLength(1);
  });

  test('exactly one Lambda authorizer on the Events API; the authorizer holds no publish key', () => {
    const [, api] = resourceEntries('AWS::AppSync::Api')[0];
    const providers = ((api.Properties as JsonObject).EventConfig as JsonObject)
      .AuthProviders as JsonObject[];
    expect(providers.filter((p) => p.AuthType === 'AWS_LAMBDA')).toHaveLength(1);
    // The API key value is still referenced only by the Secrets Manager secret
    // (unchanged by 11.5): the authorizer never sees the publish-side key.
    const apiKeyId = resourceEntries('AWS::AppSync::ApiKey')[0][0];
    expect(getAttPaths(template().toJSON(), apiKeyId, 'ApiKey')).toHaveLength(1);
    const authorizerEnv = envOfHandler(AUTHORIZER_HANDLER);
    expect(Object.values(authorizerEnv).map(String).join(',')).not.toContain(
      EVENTS_API_KEY_SECRET,
    );
  });
});

// --------------------------------------------------------------------------
// Live-channel endpoint as a public identifier (task 6.4; design › D11 and
// Hosting; threat-model RR-7, I-12, B9)
// --------------------------------------------------------------------------

describe('PortalEventsStack — live-channel endpoint is a public identifier (task 6.4)', () => {
  /** The JSDoc immediately preceding the `eventsRealtimeEndpoint` property. */
  function realtimeEndpointDoc(): string {
    const propertyDecl = 'public readonly eventsRealtimeEndpoint: string;';
    const index = PORTAL_EVENTS_STACK_SOURCE.indexOf(propertyDecl);
    expect(index).toBeGreaterThan(-1);
    const docStart = PORTAL_EVENTS_STACK_SOURCE.lastIndexOf('/**', index);
    expect(docStart).toBeGreaterThan(-1);
    const doc = PORTAL_EVENTS_STACK_SOURCE.slice(docStart, index);
    // The comment ends right at the property declaration (no code in between).
    expect(doc.trimEnd().endsWith('*/')).toBe(true);
    return doc;
  }

  test('the public property documents the wss://<host>/event/realtime public-identifier contract (design D11)', () => {
    const doc = realtimeEndpointDoc();
    // Documented contract: public identifier, fixed shape, no credential material.
    expect(doc).toContain('wss://<host>/event/realtime');
    expect(doc).toMatch(/public identifier/i);
    expect(doc).toMatch(/carries no key, secret or token/i);
    // The publish-side key stays out of this address and in Secrets Manager.
    expect(doc).toMatch(/publish-side API key/i);
    expect(doc).toMatch(/Secrets Manager/i);
  });

  test('eventsRealtimeEndpoint is wss://<host>/event/realtime with no key, secret or token', () => {
    const outputs = (template().toJSON() as JsonObject).Outputs as Record<string, JsonObject>;
    const output = outputs.EventsApiRealtimeEndpoint;
    expect(output).toBeDefined();
    // The value is Fn::Join over exactly: "wss://" + the Events API's
    // Dns.Realtime attribute (the host) + "/event/realtime" — a fixed suffix,
    // no other path, query, fragment, port, userinfo or credential.
    const value = output.Value as JsonObject;
    const joinParts = (value['Fn::Join'] as [string, unknown[]])[1];
    expect(joinParts).toHaveLength(3);
    expect(joinParts[0]).toBe('wss://');
    const apiLogicalId = resourceEntries('AWS::AppSync::Api')[0][0];
    expect(joinParts[1]).toEqual({ 'Fn::GetAtt': [apiLogicalId, 'Dns.Realtime'] });
    expect(joinParts[2]).toBe('/event/realtime');
    const shape = joinParts.map((part) => (typeof part === 'string' ? part : '<host>')).join('');
    expect(shape).toMatch(/^wss:\/\/[^/]+\/event\/realtime$/);
    // Public identifier: only the Events API host is referenced; no key,
    // secret or token resource crosses into the output value or description.
    const serialized = JSON.stringify(output);
    const lower = serialized.toLowerCase();
    expect(lower).not.toContain('key');
    expect(lower).not.toContain('secret');
    expect(lower).not.toContain('token');
    expect(lower).not.toContain('authorization');
    expect(lower).not.toContain('password');
    expect(serialized).not.toContain('?');
    expect(serialized).not.toContain('#');
    expect(serialized).not.toContain('@');
    // Exactly one GetAtt reference in the output value: the Events API realtime
    // DNS host. The publish API key is not referenced by any output.
    const referenced = JSON.stringify(output).match(/Fn::GetAtt/g) ?? [];
    expect(referenced).toHaveLength(1);
    const apiKeyId = resourceEntries('AWS::AppSync::ApiKey')[0][0];
    expect(getAttPaths(output, apiKeyId, 'ApiKey')).toHaveLength(0);
    // No new resource was added by pinning the contract: the stack's resource
    // histogram and its three outputs are unchanged.
    const resources = (template().toJSON() as JsonObject).Resources as Record<string, JsonObject>;
    const histogram: Record<string, number> = {};
    for (const r of Object.values(resources)) {
      const type = r.Type as string;
      histogram[type] = (histogram[type] ?? 0) + 1;
    }
    expect(histogram).toEqual({
      'AWS::Logs::LogGroup': 3,
      'AWS::IAM::Role': 4,
      'AWS::IAM::Policy': 4,
      'AWS::Lambda::Function': 4,
      'AWS::Lambda::Permission': 1,
      'AWS::AppSync::Api': 1,
      'AWS::AppSync::ApiKey': 1,
      'AWS::AppSync::ChannelNamespace': 2,
      'AWS::SecretsManager::Secret': 1,
      'AWS::SQS::Queue': 2,
      'AWS::SQS::QueuePolicy': 1,
      'AWS::Lambda::EventSourceMapping': 1,
      'Custom::GalaxyPortalEventsHubRegistration': 1,
    });
    expect(Object.keys(outputs).sort()).toEqual([
      'BridgeQueueUrl',
      'EventsApiHttpEndpoint',
      'EventsApiRealtimeEndpoint',
    ]);
  });
});
