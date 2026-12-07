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
    expect(env.GALAXY_OUTBOX_TABLES).toBe(
      'demo_outbox,product_catalog_outbox,service_catalog_outbox,product_ordering_outbox,party_account_outbox',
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