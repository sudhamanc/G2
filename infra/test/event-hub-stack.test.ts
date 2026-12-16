import * as fs from 'node:fs';
import * as os from 'node:os';
import * as path from 'node:path';
import * as cdk from 'aws-cdk-lib';
import { Template } from 'aws-cdk-lib/assertions';
import { EventHubStack } from '../lib/event-hub-stack';

/**
 * Event-hub stack tests (add-event-hub tasks 6.1–6.3). The stack is
 * instantiated with the Foundation + Identity outputs it consumes, then
 * asserted via Template.fromStack. Synth stages the Lambda assets (uv local
 * bundling), so the template is synthesized once in `beforeAll` and reused.
 *
 * Coverage:
 *  - 6.1: the bus, the two DynamoDB tables, the explicit stage throttle, and
 *    the D8/D10 Cedar policy text (operator actions + the demo publish
 *    binding; the blanket Client grant is NOT used).
 *  - 6.2: the demo consumer's pre-provisioned delivery queue + DLQ
 *    (maxReceiveCount 5) + the event source mapping (batchSize 1).
 *  - 6.3 (TM-02): the three internal Lambdas (demo-publisher, demo-consumer,
 *    event-hub-sweeper) have ZERO FunctionUrl/Url resources and no API Gateway
 *    route — none of them is a public endpoint.
 *  - fix-event-hub-followups 5.1: the shared activation probe queue
 *    (galaxy-eventhub-_probe), the API function's rule-lifecycle IAM deltas
 *    (DeleteRule + RemoveTargets in, DisableRule out) and the sweeper's
 *    reconciliation grants (ListRules/ListTagsForResource/DeleteRule).
 */

// Synth once and reuse: the stack bundles six Python Lambdas (uv), so
// re-synthesizing per test would be needlessly slow. The template is read-only.
let cachedTemplate: Template | undefined;

function synthEventHub(): Template {
  if (cachedTemplate) {
    return cachedTemplate;
  }
  const app = new cdk.App({
    outdir: fs.mkdtempSync(path.join(os.tmpdir(), 'galaxy-event-hub-test-')),
  });
  cdk.Tags.of(app).add('project', 'galaxy');
  cdk.Tags.of(app).add('env', 'dev');
  const stack = new EventHubStack(app, 'Galaxy-dev-EventHub', {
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
    m2mClientId: 'm2m-client-id-1234',
    componentM2mClientIds:
      'component-m2m-id-1234,service-catalog-m2m-id-5678,party-account-m2m-id-9012',
  });
  cachedTemplate = Template.fromStack(stack);
  return cachedTemplate;
}

// The six Python Lambdas bundle with uv (manylinux aarch64 wheels); a cold
// cache can be slow, so the one-time synth gets a generous timeout.
beforeAll(() => {
  synthEventHub();
}, 300_000);

/** All Cedar policy statements in the stack. */
function cedarStatements(): string[] {
  const policies = synthEventHub().findResources('AWS::VerifiedPermissions::Policy');
  return Object.values(policies).map(
    (p) =>
      (p.Properties as { Definition?: { Static?: { Statement?: string } } }).Definition
        ?.Static?.Statement ?? '',
  );
}

/** Lambda logical IDs whose Handler is one of the given handlers. */
function functionIdsByHandler(handlers: string[]): string[] {
  const functions = synthEventHub().findResources('AWS::Lambda::Function');
  return Object.entries(functions)
    .filter(([, f]) => handlers.includes((f.Properties as { Handler?: string }).Handler ?? ''))
    .map(([id]) => id);
}

describe('EventHubStack — bus and tables (6.1)', () => {
  test('EventBridge custom bus galaxy-events', () => {
    synthEventHub().hasResourceProperties('AWS::Events::EventBus', {
      Name: 'galaxy-events',
    });
  });

  test('dedupe table: PK consumer_event_id, TTL expires_at, on-demand', () => {
    synthEventHub().hasResourceProperties('AWS::DynamoDB::Table', {
      TableName: 'galaxy-event-dedupe',
      BillingMode: 'PAY_PER_REQUEST',
      KeySchema: [{ AttributeName: 'consumer_event_id', KeyType: 'HASH' }],
      TimeToLiveSpecification: { AttributeName: 'expires_at', Enabled: true },
    });
  });

  test('demo faults table: PK fault_key, on-demand', () => {
    synthEventHub().hasResourceProperties('AWS::DynamoDB::Table', {
      TableName: 'galaxy-event-demo-faults',
      BillingMode: 'PAY_PER_REQUEST',
      KeySchema: [{ AttributeName: 'fault_key', KeyType: 'HASH' }],
    });
  });
});

describe('EventHubStack — HTTP API throttle (6.1, TM-04)', () => {
  test('stage throttle is set explicitly: rateLimit 100, burstLimit 50', () => {
    // GalaxyHttpApi applies the throttle to the stage's DefaultRouteSettings.
    synthEventHub().hasResourceProperties('AWS::ApiGatewayV2::Stage', {
      DefaultRouteSettings: {
        ThrottlingRateLimit: 100,
        ThrottlingBurstLimit: 50,
      },
    });
  });

  test('the authorizer seam is unset (no JWT authorizer on the API)', () => {
    // design › Security and IAM: handler-side auth; the gateway authorizer is
    // deliberately unset. A JWT authorizer would be an AWS::ApiGatewayV2::Authorizer.
    expect(synthEventHub().findResources('AWS::ApiGatewayV2::Authorizer')).toEqual({});
  });
});

describe('EventHubStack — Cedar policies (6.1, D8/D10)', () => {
  test('the eventOperator policy binds the seven operator actions to the role', () => {
    const operator = cedarStatements().find((s) =>
      s.includes('roles.contains("eventOperator")'),
    );
    expect(operator).toBeDefined();
    for (const action of [
      'registerHub',
      'listHub',
      'retrieveHub',
      'unregisterHub',
      'listDeadLetter',
      'retrieveDeadLetter',
      'redriveDeadLetter',
    ]) {
      expect(operator).toContain(`GalaxyIdentity::Action::"${action}"`);
    }
    // ICA-08 pattern: the role-keyed policy is guarded on the principal type.
    expect(operator).toContain('principal is User');
  });

  test('the D10 demo publish binding pins the M2M client to sourceComponent "demo"', () => {
    const statements = cedarStatements();
    const d10 = statements.find((s) => s.includes('context.sourceComponent == "demo"'));
    expect(d10).toBeDefined();
    expect(d10).toContain('publishEvent');
    // The demo M2M client is pinned by id (Client::<client-id>), not a blanket grant.
    expect(d10).toContain('Client::"m2m-client-id-1234"');
    // threat-model T-3: the blanket `permit(principal is Client, …publishEvent…)`
    // is deliberately NOT used.
    expect(
      statements.some((s) => s.includes('principal is Client') && s.includes('publishEvent')),
    ).toBe(false);
  });

  test('both policy names carry the name/ prefix (the delivered ICA fix)', () => {
    const policies = synthEventHub().findResources('AWS::VerifiedPermissions::Policy');
    const names = Object.values(policies).map(
      (p) => (p.Properties as { Name?: string }).Name ?? '',
    );
    expect(names).toHaveLength(2);
    for (const name of names) {
      expect(name).toMatch(/^name\//);
    }
  });
});

describe('EventHubStack — eventOperator group (6.1)', () => {
  test('the eventOperator Cognito group is created additively', () => {
    synthEventHub().hasResourceProperties('AWS::Cognito::UserPoolGroup', {
      GroupName: 'eventOperator',
    });
  });
});

describe('EventHubStack — demo consumer queue + DLQ + ESM (6.2)', () => {
  test('the delivery queue has a DLQ with maxReceiveCount 5', () => {
    const queues = synthEventHub().findResources('AWS::SQS::Queue');
    const delivery = Object.values(queues).find(
      (q) => (q.Properties as { QueueName?: string }).QueueName === 'galaxy-eventhub-demo-consumer',
    );
    expect(delivery).toBeDefined();
    // The template renders RedrivePolicy as an object (CFN serializes it).
    const raw = (delivery?.Properties as { RedrivePolicy?: unknown }).RedrivePolicy;
    const redrive = typeof raw === 'string' ? JSON.parse(raw) : raw;
    expect((redrive as { maxReceiveCount?: number }).maxReceiveCount).toBe(5);
    // The redrive target is the demo DLQ.
    expect(
      JSON.stringify((redrive as { deadLetterTargetArn?: unknown }).deadLetterTargetArn),
    ).toContain('DemoDeliveryDlq');
  });

  test('retentions: delivery queue 4 days, DLQ 14 days', () => {
    const queues = synthEventHub().findResources('AWS::SQS::Queue');
    const byName = new Map(
      Object.values(queues).map((q) => [
        (q.Properties as { QueueName?: string }).QueueName,
        q,
      ]),
    );
    const delivery = byName.get('galaxy-eventhub-demo-consumer');
    const dlq = byName.get('galaxy-eventhub-demo-consumer-dlq');
    expect(delivery).toBeDefined();
    expect(dlq).toBeDefined();
    // 4 days = 345600 s; 14 days = 1209600 s (SQS retention guidance).
    expect((delivery?.Properties as { MessageRetentionPeriod?: number }).MessageRetentionPeriod).toBe(
      345600,
    );
    expect((dlq?.Properties as { MessageRetentionPeriod?: number }).MessageRetentionPeriod).toBe(
      1209600,
    );
  });

  test('the event source mapping: batchSize 1, ReportBatchItemFailures, source = delivery queue', () => {
    const esms = Object.values(
      synthEventHub().findResources('AWS::Lambda::EventSourceMapping'),
    );
    expect(esms).toHaveLength(1);
    const props = esms[0].Properties as {
      BatchSize?: number;
      FunctionResponseTypes?: string[];
      EventSourceArn?: unknown;
    };
    expect(props.BatchSize).toBe(1);
    expect(props.FunctionResponseTypes).toContain('ReportBatchItemFailures');
    // The ESM consumes the pre-provisioned delivery queue.
    expect(JSON.stringify(props.EventSourceArn)).toContain('DemoDeliveryQueue');
  });

  test('the delivery queue policy restricts EventBridge delivery to this account over TLS', () => {
    const policies = synthEventHub().findResources('AWS::SQS::QueuePolicy');
    const docs = Object.values(policies).map(
      (p) => JSON.stringify((p.Properties as { PolicyDocument?: unknown }).PolicyDocument),
    );
    // The EventBridge delivery grant (events.amazonaws.com, this account, TLS).
    expect(docs.some((d) => d.includes('events.amazonaws.com') && d.includes('aws:SourceAccount'))).toBe(
      true,
    );
    // The SSL-only Deny (AwsSolutions-SQS4).
    expect(docs.some((d) => d.includes('"Deny"') && d.includes('aws:SecureTransport'))).toBe(true);
  });
});

describe('EventHubStack — TM-02: internal Lambdas are not public endpoints (6.3)', () => {
  const INTERNAL_HANDLERS = [
    'event_hub.demo.publisher.handler',
    'event_hub.demo.consumer.handler',
    'event_hub.sweeper.handler',
  ];

  test('the stack has ZERO Lambda function URLs', () => {
    expect(synthEventHub().findResources('AWS::Lambda::Url')).toEqual({});
  });

  test('the three internal Lambdas exist and have no API Gateway route', () => {
    const internalIds = functionIdsByHandler(INTERNAL_HANDLERS);
    // All three internal Lambdas are present.
    expect(internalIds).toHaveLength(3);

    // No API Gateway integration references any of them.
    const integrations = synthEventHub().findResources('AWS::ApiGatewayV2::Integration');
    const uris = Object.values(integrations).map((i) =>
      JSON.stringify((i.Properties as { IntegrationUri?: unknown }).IntegrationUri),
    );
    expect(uris.length).toBeGreaterThan(0);
    for (const logicalId of internalIds) {
      for (const uri of uris) {
        expect(uri).not.toContain(logicalId);
      }
    }
  });

  test('the only API Gateway integration targets the hub API Lambda', () => {
    const integrations = synthEventHub().findResources('AWS::ApiGatewayV2::Integration');
    const uris = Object.values(integrations).map((i) =>
      JSON.stringify((i.Properties as { IntegrationUri?: unknown }).IntegrationUri),
    );
    // Exactly one integration (all six routes share it), targeting the router.
    expect(uris).toHaveLength(1);
    const apiIds = functionIdsByHandler(['event_hub.router.handler']);
    expect(apiIds).toHaveLength(1);
    expect(uris[0]).toContain(apiIds[0]);
  });
});

describe('EventHubStack — sweeper schedule + demo publisher wiring (6.1)', () => {
  test('the sweeper registry includes product_catalog_outbox (add-product-catalog task 6.2)', () => {
    // Additive sweeper-registry entry: the hub sweeper iterates
    // GALAXY_OUTBOX_TABLES; product_catalog_outbox joins demo_outbox and
    // nothing else in EventHub changes.
    const sweeperIds = functionIdsByHandler(['event_hub.sweeper.handler']);
    expect(sweeperIds).toHaveLength(1);
    const functions = synthEventHub().findResources('AWS::Lambda::Function');
    const env =
      (functions[sweeperIds[0]].Properties as {
        Environment?: { Variables?: Record<string, unknown> };
      }).Environment?.Variables ?? {};
    // add-product-ordering task 7.1: product_ordering_outbox joins the
    // registry (additive; nothing else in EventHub changes).
    // add-party-account task 8.1: party_account_outbox joins the registry
    // (additive; nothing else in EventHub changes).
    // add-service-ordering task 7.1: service_ordering_outbox joins too (the
    // table exists — Galaxy-dev-ServiceOrdering deployed; m-0367 option (a)).
    // add-inventory-sync task 8.1: inventory_sync_outbox joins it (additive;
    // nothing else in EventHub changes).
    // add-model-registry task 6.1: model_registry_outbox joins it (additive;
    // nothing else in EventHub changes).
    // add-nrm-simulator-and-billing-bridge task 8.1: billing_bridge_outbox
    // joins it (additive; the sweeper republishes the bridge's outbox rows).
    // add-project-management-core task 7.1: project_outbox joins it
    // (additive; the ProjectManagement stack's migration CR creates the
    // table — the sweeper republishes its unpublished rows).
    // add-orchestration task 7.1: orchestration_outbox joins it (additive;
    // the Orchestration stack's migration CR creates the table — the sweeper
    // republishes its unpublished rows).
    // add-appointment-flowback task 8.2: hub_outbox joins it (additive; the
    // IntegrationHub stack's migration CR creates the table — migration
    // 0019; the sweeper's per-table fault containment tolerates the table
    // pre-deploy, so the deploy order is safe in either direction).
    // add-notification-service task 8.2: notification_outbox joins it
    // (additive; the Notifications stack's migration CR creates the table —
    // migration 0017. Recorded caveat: the Notifications stack owns a
    // DEDICATED DSQL cluster while this sweeper connects to the SHARED
    // Foundation cluster, so the entry finds no table here until the cluster
    // question is arbitrated — board challenge; the per-table containment
    // logs a TableSweepFailures each run in the meantime).
    expect(env.GALAXY_OUTBOX_TABLES).toBe(
      'demo_outbox,product_catalog_outbox,service_catalog_outbox,product_ordering_outbox,service_ordering_outbox,party_account_outbox,inventory_sync_outbox,model_registry_outbox,billing_bridge_outbox,project_outbox,orchestration_outbox,hub_outbox,notification_outbox',
    );
  });

  test('the sweeper is scheduled at rate(1 minute) targeting the sweeper Lambda', () => {
    const schedules = Object.values(
      synthEventHub().findResources('AWS::Scheduler::Schedule'),
    );
    expect(schedules).toHaveLength(1);
    const props = schedules[0].Properties as {
      ScheduleExpression?: string;
      Target?: Array<{ Arn?: unknown }>;
    };
    expect(props.ScheduleExpression).toBe('rate(1 minute)');
    const sweeperIds = functionIdsByHandler(['event_hub.sweeper.handler']);
    expect(sweeperIds).toHaveLength(1);
    expect(JSON.stringify(props.Target)).toContain(sweeperIds[0]);
  });

  test('TM-06 (RS-01): a CloudWatch alarm on the sweeper PublishFailures metric', () => {
    // The sweeper emits PublishFailures (Powertools, namespace Galaxy) on every
    // republish failure; the alarm (Sum >= 1 over 5 min, notBreaching) keeps a
    // persistently failing outbox row from being silent.
    synthEventHub().hasResourceProperties('AWS::CloudWatch::Alarm', {
      Namespace: 'Galaxy',
      MetricName: 'PublishFailures',
      Statistic: 'Sum',
      Period: 300,
      EvaluationPeriods: 1,
      Threshold: 1,
      ComparisonOperator: 'GreaterThanOrEqualToThreshold',
      TreatMissingData: 'notBreaching',
    });
  });

  test('tm-4 (add-appointment-flowback 8.5): the quarantine alarm covers hub_outbox', () => {
    // tm-4 evidence (build stage): the alarm watches the DIMENSIONLESS
    // PublishFailures metric — the sweeper's per-row failure path emits it for
    // EVERY registered outbox table, so a hub_outbox row quarantined after 5
    // failed attempts is covered the moment hub_outbox joins
    // GALAXY_OUTBOX_TABLES (asserted above). The alarm description is
    // table-agnostic and names the quarantine path; the sweeper's own unit
    // tests (services/event-hub/tests/test_sweeper.py ›
    // test_quarantine_after_5_attempts) prove the table-generic quarantine +
    // QuarantinedRows metric the alarm rides on.
    const alarms = synthEventHub().findResources('AWS::CloudWatch::Alarm');
    const sweeperAlarm = Object.values(alarms).find(
      (a) => (a.Properties as { AlarmName?: string }).AlarmName ===
        'galaxy-dev-eventhub-sweeper-publish-failures',
    );
    expect(sweeperAlarm).toBeDefined();
    const description = (sweeperAlarm!.Properties as { AlarmDescription?: string })
      .AlarmDescription ?? '';
    expect(description).toContain('hub_outbox');
    // The metric has NO dimensions (the alarm must not pin a table): the
    // template renders no Dimensions property on the alarm.
    expect((sweeperAlarm!.Properties as { Dimensions?: unknown }).Dimensions).toBeUndefined();
  });

  test('the demo publisher is wired to the hub publish URL + M2M token endpoint', () => {
    const publisherIds = functionIdsByHandler(['event_hub.demo.publisher.handler']);
    expect(publisherIds).toHaveLength(1);
    const functions = synthEventHub().findResources('AWS::Lambda::Function');
    const env =
      (functions[publisherIds[0]].Properties as {
        Environment?: { Variables?: Record<string, unknown> };
      }).Environment?.Variables ?? {};
    // The publish URL is an Fn::Join (the API endpoint token + the base path).
    expect(JSON.stringify(env.GALAXY_HUB_PUBLISH_URL)).toContain('/tmf-api/event/v4/publish');
    expect(String(env.GALAXY_AUTH_TOKEN_ENDPOINT)).toContain(
      'amazoncognito.com/oauth2/token',
    );
    expect(env.GALAXY_M2M_CLIENT_ID).toBe('m2m-client-id-1234');
  });

  test('the hub API audience folds in the component M2M client ids (ADR-0004, m-0076 fix)', () => {
    // The hub API function's GALAXY_AUTH_AUDIENCE must list the PKCE client,
    // the identity M2M client AND the component M2M publisher client ids, so a
    // component publisher's dedicated token passes tmf_handler audience
    // validation before the Cedar publishEvent binding is evaluated.
    const apiIds = functionIdsByHandler(['event_hub.router.handler']);
    expect(apiIds).toHaveLength(1);
    const functions = synthEventHub().findResources('AWS::Lambda::Function');
    const env =
      (functions[apiIds[0]].Properties as {
        Environment?: { Variables?: Record<string, unknown> };
      }).Environment?.Variables ?? {};
    const audience = String(env.GALAXY_AUTH_AUDIENCE);
    expect(audience).toContain('web-client-id-1234');
    expect(audience).toContain('m2m-client-id-1234');
    expect(audience).toContain('component-m2m-id-1234');
    expect(audience).toContain('service-catalog-m2m-id-5678');
    // add-party-account task 8.1 (D9): the party-account publisher client id
    // folds into the audience automatically (the ComponentIdentities
    // PUBLISHER_REGISTRY list is the source).
    expect(audience).toContain('party-account-m2m-id-9012');
  });
});

/** One IAM policy statement as it appears in the synthesized template. */
interface RoleStatement {
  Action?: string | string[];
  Resource?: unknown;
}

/**
 * The IAM policy statements attached to a Lambda function's execution role
 * (GalaxyPythonFunction attaches `policyStatements` via `role.addToPolicy`,
 * which renders each statement as a separate AWS::IAM::Policy resource bound
 * to the role the function's `Role` property references).
 */
function statementsForFunction(handler: string): RoleStatement[] {
  const template = synthEventHub();
  const ids = functionIdsByHandler([handler]);
  expect(ids).toHaveLength(1);
  const functions = template.findResources('AWS::Lambda::Function');
  // The function's Role is a Ref or Fn::GetAtt on the execution role.
  const roleProp = (functions[ids[0]].Properties as {
    Role?: { Ref?: string; 'Fn::GetAtt'?: [string, string] };
  }).Role;
  const roleLogicalId = roleProp?.Ref ?? roleProp?.['Fn::GetAtt']?.[0];
  expect(roleLogicalId).toBeDefined();
  const policies = template.findResources('AWS::IAM::Policy');
  return Object.values(policies)
    .filter((p) =>
      JSON.stringify((p.Properties as { Roles?: unknown }).Roles).includes(roleLogicalId as string),
    )
    .flatMap((p) => {
      const stmts =
        (p.Properties as { PolicyDocument?: { Statement?: RoleStatement | RoleStatement[] } })
          .PolicyDocument?.Statement ?? [];
      return Array.isArray(stmts) ? stmts : [stmts];
    });
}

function actionsOf(statement: RoleStatement): string[] {
  return Array.isArray(statement.Action) ? statement.Action : [statement.Action ?? ''];
}

/**
 * fix-event-hub-followups task 5.1 (design › Security and IAM › CDK changes;
 * threat-model T-13/T-14): the shared activation probe queue, the API
 * function's rule-lifecycle deltas (DeleteRule + RemoveTargets in,
 * DisableRule out) and the sweeper's reconciliation grants.
 */
describe('EventHubStack — activation probe queue + IAM deltas (fix-event-hub-followups 5.1)', () => {
  test('the probe queue galaxy-eventhub-_probe: 300 s retention, 5 s visibility, no DLQ, owner=event-hub', () => {
    const queues = synthEventHub().findResources('AWS::SQS::Queue');
    const probe = Object.values(queues).find(
      (q) => (q.Properties as { QueueName?: string }).QueueName === 'galaxy-eventhub-_probe',
    );
    expect(probe).toBeDefined();
    const props = probe?.Properties as {
      MessageRetentionPeriod?: number;
      VisibilityTimeout?: number;
      RedrivePolicy?: unknown;
      Tags?: Array<{ Key?: string; Value?: string }>;
    };
    // 300 s retention, 5 s visibility timeout (design › Security and IAM).
    expect(props.MessageRetentionPeriod).toBe(300);
    expect(props.VisibilityTimeout).toBe(5);
    // NO DLQ: an internal probe has nothing to redrive.
    expect(props.RedrivePolicy).toBeUndefined();
    // Hub-owned: the owner tag is what lets the hub delete it on registration
    // compensation (the demo queue deliberately carries no owner tag).
    expect(props.Tags).toContainEqual({ Key: 'owner', Value: 'event-hub' });
  });

  test('the probe queue policy: EventBridge delivery (this account, TLS) + SSL-only deny', () => {
    // The probe queue's policy document references its ARN via Fn::GetAtt on
    // the ProbeQueue logical id.
    const policies = synthEventHub().findResources('AWS::SQS::QueuePolicy');
    const probeDocs = Object.values(policies)
      .map((p) => JSON.stringify((p.Properties as { PolicyDocument?: unknown }).PolicyDocument))
      .filter((d) => d.includes('ProbeQueue'));
    expect(probeDocs.length).toBeGreaterThan(0);
    // The EventBridge delivery grant (events.amazonaws.com, this account, TLS)
    // — mirrors the delivered demo-queue pattern.
    expect(
      probeDocs.some((d) => d.includes('events.amazonaws.com') && d.includes('aws:SourceAccount')),
    ).toBe(true);
    // The SSL-only Deny (AwsSolutions-SQS4).
    expect(
      probeDocs.some((d) => d.includes('"Deny"') && d.includes('aws:SecureTransport')),
    ).toBe(true);
  });

  test('the API function policy adds DeleteRule + RemoveTargets and contains NO DisableRule', () => {
    const stmts = statementsForFunction('event_hub.router.handler');
    const all = JSON.stringify(stmts);
    // T-13 build-verify: the rule-lifecycle deltas landed exactly.
    expect(all).toContain('events:DeleteRule');
    expect(all).toContain('events:RemoveTargets');
    // m-0346: the delete path removes a rule's targets before DeleteRule
    // (ListTargetsByRule → RemoveTargets → DeleteRule).
    expect(all).toContain('events:ListTargetsByRule');
    // DisableRule is REMOVED — no code path calls it after D2 (least privilege).
    expect(all).not.toContain('events:DisableRule');
    // The unchanged rule-lifecycle grants stay.
    for (const action of [
      'events:PutRule',
      'events:TagResource',
      'events:PutTargets',
      'events:DescribeRule',
    ]) {
      expect(all).toContain(action);
    }
    // Both rule ARN forms stay in the scoped resource list, as delivered.
    expect(all).toContain('galaxy-eventhub-*');
    expect(all).toContain('galaxy-events/galaxy-eventhub-*');
  });

  test('the sweeper grants ListRules on rule/<bus>/* (DEF-6.2-3), the reconciliation actions, and the SQS queue-reclaim pair (m-0372)', () => {
    const stmts = statementsForFunction('event_hub.sweeper.handler');
    // DEF-6.2-3 (board m-0364): EventBridge evaluates events:ListRules against
    // `rule/<bus-name>/*` — NOT the bus ARN. ListRules gets its OWN statement
    // scoped to exactly that form (as narrow as the service requires).
    const listRules = stmts.filter((s) =>
      actionsOf(s).includes('events:ListRules'),
    );
    expect(listRules).toHaveLength(1);
    expect(actionsOf(listRules[0])).toEqual(['events:ListRules']);
    expect(JSON.stringify(listRules[0])).toContain('rule/galaxy-events/*');
    // The reconciliation actions live in a SEPARATE statement (no ListRules).
    const reconciliation = stmts.filter((s) => {
      const actions = actionsOf(s);
      return (
        actions.includes('events:ListTagsForResource') &&
        actions.includes('events:DeleteRule') &&
        !actions.includes('events:ListRules')
      );
    });
    expect(reconciliation).toHaveLength(1);
    // m-0346: the orphan deletion removes a rule's targets before DeleteRule
    // (ListTargetsByRule → RemoveTargets → DeleteRule).
    const reconActions = actionsOf(reconciliation[0]);
    expect(reconActions).toContain('events:ListTargetsByRule');
    expect(reconActions).toContain('events:RemoveTargets');
    // No DisableRule anywhere in the sweeper policy (D2 deletes, never disables).
    expect(JSON.stringify(stmts)).not.toContain('events:DisableRule');
    const reconDoc = JSON.stringify(reconciliation[0]);
    // The rule grants use the hub namespace, including the `rule/<bus>/<name>`
    // tag-check ARN form for ListTagsForResource.
    expect(reconDoc).toContain('galaxy-eventhub-*');
    expect(reconDoc).toContain('galaxy-events/galaxy-eventhub-*');
    // m-0372: the queue-reclaim pair (GetQueueUrl + DeleteQueue) on the hub
    // queue namespace — exactly those two actions, nothing more.
    const reclaim = stmts.filter((s) => {
      const actions = actionsOf(s);
      return (
        actions.includes('sqs:GetQueueUrl') || actions.includes('sqs:DeleteQueue')
      );
    });
    expect(reclaim).toHaveLength(1);
    expect(actionsOf(reclaim[0]).sort()).toEqual([
      'sqs:DeleteQueue',
      'sqs:GetQueueUrl',
    ]);
    expect(JSON.stringify(reclaim[0])).toContain(
      'arn:aws:sqs:us-east-2:123456789012:galaxy-eventhub-*',
    );
  });

  test('the API function env carries the activation budget + probe queue name', () => {
    const apiIds = functionIdsByHandler(['event_hub.router.handler']);
    const functions = synthEventHub().findResources('AWS::Lambda::Function');
    const env =
      (functions[apiIds[0]].Properties as {
        Environment?: { Variables?: Record<string, string> };
      }).Environment?.Variables ?? {};
    // design › Configuration: the activation window (seconds) and the probe
    // queue name (test seam) are set by CDK.
    expect(env.GALAXY_EVENTHUB_ACTIVATION_BUDGET_S).toBe('20');
    expect(env.GALAXY_EVENTHUB_PROBE_QUEUE).toBe('galaxy-eventhub-_probe');
  });
});