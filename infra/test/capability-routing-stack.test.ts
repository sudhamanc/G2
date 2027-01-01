import * as fs from 'node:fs';
import * as os from 'node:os';
import * as path from 'node:path';
import * as cdk from 'aws-cdk-lib';
import { Template } from 'aws-cdk-lib/assertions';
// AccessLogFormat lives in the REST API module and is reused for HTTP API
// stage access-log formatting (IAccessLogSettings.format is typed against it).
import { AccessLogFormat } from 'aws-cdk-lib/aws-apigateway';
import { IdentityStack } from '../lib/identity-stack';
import { IntegrationHubStack } from '../lib/integration-hub-stack';
import { OrchestrationStack } from '../lib/orchestration-stack';

/**
 * Capability-routing stack invariants (add-capability-registry task 4.3;
 * design › §10, §11, §15.1; threat-model V-11, I-5).
 *
 * The change is additive infrastructure only: Cedar schema entries + two
 * integrationEngineer role policies in Identity, one named-Client policy in
 * IntegrationHub when `orchestrationM2mClientId` is set, and `GALAXY_HUB_URL`
 * in the orchestration router + coordinator environments (plan-item already
 * had it). This suite pins the invariants that prove that shape:
 *
 *  - the Cedar schema carries the three capability-routing actions, the four
 *    entity types and `ManualTask` on `viewOrchestrationData` /
 *    `orchestrationCommand`, and the two exact `name/capabilityRouting*`
 *    role statements;
 *  - `name/orchestrationCapabilityResolution` is emitted only when
 *    `orchestrationM2mClientId` is set and absent otherwise, from a literal
 *    stack prop (no cross-stack import / no CFN cycle);
 *  - `GALAXY_HUB_URL` appears on the orchestration router, coordinator and
 *    plan-item functions only, and the router/coordinator/plan-item env key
 *    sets, IAM action sets and resource-type counts are the delivered ones
 *    (no new IAM grant, secret, stack, function, queue, schedule or table);
 *  - the HTTP API access-log format stays
 *    `AccessLogFormat.jsonWithStandardFields()` (I-5: no query string, so
 *    resolution context values are never logged).
 */

// Synth once and reuse per scenario: the stacks bundle Python Lambdas (uv), so
// re-synthesizing per test would be needlessly slow. Templates are read-only.
let identityTemplate: Template | undefined;
let hubAbsentTemplate: Template | undefined;
let hubOrchestrationTemplate: Template | undefined;
let orchestrationTemplate: Template | undefined;

const HUB_PUBLISH_URL = 'https://hub-api.example.com/tmf-api/event/v4/publish';
const HUB_API_URL = 'https://hub-api.example.com';
const HUB_URL = 'https://integration-hub-api.example.com';
const SERVICE_ORDERING_API_URL = 'https://service-ordering-api.example.com';
const PRODUCT_ORDERING_API_URL = 'https://product-ordering-api.example.com';
const SERVICE_CATALOG_API_URL = 'https://service-catalog-api.example.com';
const AUTH_TOKEN_ENDPOINT =
  'https://galaxy-dev-users.auth.us-east-2.amazoncognito.com/oauth2/token';
const ORCHESTRATION_M2M_CLIENT_ID = 'orchestration-m2m-id-5678';
const INVENTORY_SYNC_M2M_CLIENT_ID = 'inventory-sync-m2m-id-1234';
const INTEGRATION_HUB_PUBLISHER_CLIENT_ID = 'integration-hub-m2m-id-3456';

/** The delivered stack names declared in `infra/bin/galaxy.ts` (31 stacks). */
const DELIVERED_STACK_NAMES = [
  'Galaxy-dev-AgentRuntime',
  'Galaxy-dev-Baseline',
  'Galaxy-dev-BillingBridge',
  'Galaxy-dev-ComponentIdentities',
  'Galaxy-dev-CosmosSimulator',
  'Galaxy-dev-CpqSimulator',
  'Galaxy-dev-EmailCaptureSimulator',
  'Galaxy-dev-EventHub',
  'Galaxy-dev-Foundation',
  'Galaxy-dev-HubSeed',
  'Galaxy-dev-Identity',
  'Galaxy-dev-IdentityAccess',
  'Galaxy-dev-IntegrationHub',
  'Galaxy-dev-IntegrationHubStub',
  'Galaxy-dev-InventorySimulator',
  'Galaxy-dev-InventorySync',
  'Galaxy-dev-ModelRegistry',
  'Galaxy-dev-Notifications',
  'Galaxy-dev-NrmSimulator',
  'Galaxy-dev-Orchestration',
  'Galaxy-dev-OrderIntakeStub',
  'Galaxy-dev-OsoSimulator',
  'Galaxy-dev-PartyAccount',
  'Galaxy-dev-PartySimulator',
  'Galaxy-dev-PortalEvents',
  'Galaxy-dev-ProductCatalog',
  'Galaxy-dev-ProductOrdering',
  'Galaxy-dev-ProjectManagement',
  'Galaxy-dev-ServiceCatalog',
  'Galaxy-dev-ServiceOrdering',
  'Galaxy-dev-WebHosting',
];

function synthIdentity(): Template {
  if (identityTemplate) {
    return identityTemplate;
  }
  const app = new cdk.App({
    outdir: fs.mkdtempSync(path.join(os.tmpdir(), 'galaxy-capability-id-test-')),
  });
  cdk.Tags.of(app).add('project', 'galaxy');
  cdk.Tags.of(app).add('env', 'dev');
  const stack = new IdentityStack(app, 'Galaxy-dev-Identity', {
    env: { account: '123456789012', region: 'us-east-2' },
    dsqlClusterEndpoint: 'cluster-endpoint.example',
    dsqlClusterArn: 'arn:aws:dsql:us-east-2:123456789012:cluster/abc123',
    idempotencyTableName: 'galaxy-idempotency',
  });
  identityTemplate = Template.fromStack(stack);
  return identityTemplate;
}

function hubBaseProps(): {
  env: { account: string; region: string };
  dsqlClusterEndpoint: string;
  dsqlClusterArn: string;
  idempotencyTableName: string;
  policyStoreId: string;
  policyStoreArn: string;
  userPoolId: string;
  webClientClientId: string;
  hubAudienceClientIds: string;
  integrationHubPublisherClientId: string;
  hubPublishUrl: string;
  authTokenEndpoint: string;
} {
  return {
    env: { account: '123456789012', region: 'us-east-2' },
    dsqlClusterEndpoint: 'cluster-endpoint.example',
    dsqlClusterArn: 'arn:aws:dsql:us-east-2:123456789012:cluster/abc123',
    idempotencyTableName: 'galaxy-idempotency',
    policyStoreId: 'policy-store-id-1234',
    policyStoreArn:
      'arn:aws:verifiedpermissions:us-east-2:123456789012:policy-store/policy-store-id-1234',
    userPoolId: 'user-pool-id-1234',
    webClientClientId: 'web-client-id-1234',
    hubAudienceClientIds: INVENTORY_SYNC_M2M_CLIENT_ID,
    integrationHubPublisherClientId: INTEGRATION_HUB_PUBLISHER_CLIENT_ID,
    hubPublishUrl: HUB_PUBLISH_URL,
    authTokenEndpoint: 'https://users.example.com/oauth2/token',
  };
}

/** IntegrationHub synth WITHOUT `orchestrationM2mClientId`. */
function synthIntegrationHubAbsent(): Template {
  if (hubAbsentTemplate) {
    return hubAbsentTemplate;
  }
  const app = new cdk.App({
    outdir: fs.mkdtempSync(path.join(os.tmpdir(), 'galaxy-capability-hub-absent-')),
  });
  cdk.Tags.of(app).add('project', 'galaxy');
  cdk.Tags.of(app).add('env', 'dev');
  const stack = new IntegrationHubStack(app, 'Galaxy-dev-IntegrationHub', hubBaseProps());
  hubAbsentTemplate = Template.fromStack(stack);
  return hubAbsentTemplate;
}

/** IntegrationHub synth WITH `orchestrationM2mClientId` (the deployed path). */
function synthIntegrationHubWithOrchestration(): Template {
  if (hubOrchestrationTemplate) {
    return hubOrchestrationTemplate;
  }
  const app = new cdk.App({
    outdir: fs.mkdtempSync(path.join(os.tmpdir(), 'galaxy-capability-hub-orch-')),
  });
  cdk.Tags.of(app).add('project', 'galaxy');
  cdk.Tags.of(app).add('env', 'dev');
  const stack = new IntegrationHubStack(app, 'Galaxy-dev-IntegrationHub-OrchTest', {
    ...hubBaseProps(),
    hubAudienceClientIds: `${INVENTORY_SYNC_M2M_CLIENT_ID},${ORCHESTRATION_M2M_CLIENT_ID}`,
    orchestrationM2mClientId: ORCHESTRATION_M2M_CLIENT_ID,
  });
  hubOrchestrationTemplate = Template.fromStack(stack);
  return hubOrchestrationTemplate;
}

function synthOrchestration(): Template {
  if (orchestrationTemplate) {
    return orchestrationTemplate;
  }
  const app = new cdk.App({
    outdir: fs.mkdtempSync(path.join(os.tmpdir(), 'galaxy-capability-orch-')),
  });
  cdk.Tags.of(app).add('project', 'galaxy');
  cdk.Tags.of(app).add('env', 'dev');
  const stack = new OrchestrationStack(app, 'Galaxy-dev-Orchestration', {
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
    hubUrl: HUB_URL,
    serviceOrderingApiUrl: SERVICE_ORDERING_API_URL,
    productOrderingApiUrl: PRODUCT_ORDERING_API_URL,
    serviceCatalogApiUrl: SERVICE_CATALOG_API_URL,
    authTokenEndpoint: AUTH_TOKEN_ENDPOINT,
    m2mClientId: ORCHESTRATION_M2M_CLIENT_ID,
  });
  orchestrationTemplate = Template.fromStack(stack);
  return orchestrationTemplate;
}

// A cold uv bundle cache can be slow; one-time synth per template.
beforeAll(() => {
  synthIdentity();
  synthIntegrationHubAbsent();
  synthIntegrationHubWithOrchestration();
  synthOrchestration();
}, 900_000);

interface CedarSchema {
  GalaxyIdentity: {
    actions: Record<
      string,
      { appliesTo: { principalTypes: string[]; resourceTypes: string[] } }
    >;
    entityTypes: Record<string, unknown>;
  };
}

interface CedarPolicyProps {
  Name?: string;
  PolicyStoreId?: string;
  Definition?: { Static?: { Statement?: string } };
}

interface IamPolicyProps {
  PolicyDocument?: unknown;
}

interface LambdaFunctionProps {
  Handler?: string;
  Environment?: { Variables?: Record<string, unknown> };
}

interface StageProps {
  StageName?: string;
  AccessLogSettings?: { Format?: string; DestinationArn?: unknown };
}

/** The parsed Cedar reference schema from the Identity policy store. */
function cedarSchema(template: Template): CedarSchema {
  const stores = template.findResources('AWS::VerifiedPermissions::PolicyStore');
  const [store] = Object.values(stores);
  expect(store).toBeDefined();
  const props = store.Properties as { Schema?: { CedarJson?: string } };
  return JSON.parse(props.Schema?.CedarJson ?? '{}') as CedarSchema;
}

/** Every Cedar CfnPolicy in a template, keyed by its `name/`-prefixed name. */
function cedarPolicyStatements(template: Template): Record<string, string> {
  const policies = template.findResources('AWS::VerifiedPermissions::Policy');
  const out: Record<string, string> = {};
  for (const policy of Object.values(policies)) {
    const props = policy.Properties as CedarPolicyProps;
    if (props.Name !== undefined) {
      out[props.Name] = props.Definition?.Static?.Statement ?? '';
    }
  }
  return out;
}

/** Resource-type counts across a template (the additive-only checks). */
function resourceTypeCounts(template: Template): Record<string, number> {
  const json = template.toJSON() as {
    Resources?: Record<string, { Type?: string }>;
  };
  const counts: Record<string, number> = {};
  for (const resource of Object.values(json.Resources ?? {})) {
    const type = resource.Type ?? '';
    counts[type] = (counts[type] ?? 0) + 1;
  }
  return counts;
}

/** Type counts present in `after` but not `before` (or greater). */
function resourceTypeDelta(
  before: Record<string, number>,
  after: Record<string, number>,
): Record<string, number> {
  const delta: Record<string, number> = {};
  for (const type of new Set([...Object.keys(before), ...Object.keys(after)])) {
    const diff = (after[type] ?? 0) - (before[type] ?? 0);
    if (diff !== 0) {
      delta[type] = diff;
    }
  }
  return delta;
}

/** The action verbs in every AWS::IAM::Policy, keyed by policy logical ID. */
function iamPolicyActionSets(template: Template): Record<string, string[]> {
  const policies = template.findResources('AWS::IAM::Policy');
  const out: Record<string, string[]> = {};
  for (const [id, policy] of Object.entries(policies)) {
    const doc = (policy.Properties as IamPolicyProps).PolicyDocument;
    const actions = new Set<string>();
    const walk = (node: unknown): void => {
      if (Array.isArray(node)) {
        node.forEach(walk);
        return;
      }
      if (node !== null && typeof node === 'object') {
        for (const [key, value] of Object.entries(node as Record<string, unknown>)) {
          if (key === 'Action') {
            if (Array.isArray(value)) {
              value.forEach((action) => actions.add(String(action)));
            } else {
              actions.add(String(value));
            }
          }
          walk(value);
        }
      }
    };
    walk(doc);
    out[id] = [...actions].sort();
  }
  return out;
}

/** Every Lambda function in a template with its handler and env variables. */
function lambdaFunctions(
  template: Template,
): Array<{ id: string; handler: string; env: Record<string, unknown> }> {
  const functions = template.findResources('AWS::Lambda::Function');
  return Object.entries(functions).map(([id, fn]) => {
    const props = fn.Properties as LambdaFunctionProps;
    return {
      id,
      handler: props.Handler ?? '',
      env: props.Environment?.Variables ?? {},
    };
  });
}

/** The single function with the given handler. */
function functionByHandler(
  template: Template,
  handler: string,
): { id: string; handler: string; env: Record<string, unknown> } {
  const matches = lambdaFunctions(template).filter((fn) => fn.handler === handler);
  expect(matches).toHaveLength(1);
  return matches[0];
}

/** The `$default` stage's AccessLogSettings.Format across HTTP APIs. */
function stageAccessLogFormats(template: Template): string[] {
  const stages = template.findResources('AWS::ApiGatewayV2::Stage');
  return Object.values(stages).map((stage) => {
    const props = stage.Properties as StageProps;
    return props.AccessLogSettings?.Format ?? '';
  });
}

describe('Capability-routing stacks — no new stack (V-11)', () => {
  test('infra/bin/galaxy.ts declares exactly the 31 delivered stacks and no capability-routing stack', () => {
    const entry = fs.readFileSync(path.join(__dirname, '..', 'bin', 'galaxy.ts'), 'utf8');
    const names = [...entry.matchAll(/new\s+[A-Za-z0-9]+Stack\(app,\s*'([^']+)'/g)].map(
      (match) => match[1],
    );
    // Every stack is pinned to us-east-2 (AGENTS.md §7). The 31 include
    // Galaxy-dev-PortalEvents (add-pm-assignment-and-checklists task 11.4),
    // Galaxy-dev-WebHosting (add-web-hosting, ADR-0048) and
    // Galaxy-dev-AgentRuntime (add-agent-runtime-and-mcp-gateway task 6.4;
    // precedent add-pm-assignment-and-checklists, commit 2c372acb, m-4427);
    // this change adds no capability-routing stack.
    expect(names).toHaveLength(31);
    expect([...names].sort()).toEqual([...DELIVERED_STACK_NAMES].sort());
    for (const name of names) {
      expect(name).not.toMatch(/capab|routing/i);
    }
  });
});

describe('Identity stack — capability-routing Cedar schema and grants (V-11, design §10.2/§10.3)', () => {
  const CAPABILITY_CONFIG_RESOURCES = ['Capability', 'CapabilityAdapter', 'CapabilityRoute'];

  test('the schema carries the three capability-routing actions, the four entity types and ManualTask on both orchestration actions', () => {
    const schema = cedarSchema(synthIdentity());
    const actions = schema.GalaxyIdentity.actions;

    // design §10.3: manageCapabilityRouting / viewCapabilityRouting are
    // User-only; resolveCapability applies to [User, Client] (orchestration's
    // M2M client is pinned by the IntegrationHub named-Client policy).
    expect(actions.manageCapabilityRouting).toBeDefined();
    expect(actions.manageCapabilityRouting.appliesTo.principalTypes).toEqual(['User']);
    expect(actions.manageCapabilityRouting.appliesTo.resourceTypes).toEqual(
      CAPABILITY_CONFIG_RESOURCES,
    );
    expect(actions.viewCapabilityRouting).toBeDefined();
    expect(actions.viewCapabilityRouting.appliesTo.principalTypes).toEqual(['User']);
    expect(actions.viewCapabilityRouting.appliesTo.resourceTypes).toEqual(
      CAPABILITY_CONFIG_RESOURCES,
    );
    expect(actions.resolveCapability).toBeDefined();
    expect(actions.resolveCapability.appliesTo.principalTypes).toEqual(['User', 'Client']);
    expect(actions.resolveCapability.appliesTo.resourceTypes).toEqual(['Capability']);

    for (const actionName of [
      'manageCapabilityRouting',
      'viewCapabilityRouting',
      'resolveCapability',
    ]) {
      for (const resourceType of actions[actionName].appliesTo.resourceTypes) {
        expect(schema.GalaxyIdentity.entityTypes).toHaveProperty(resourceType);
      }
    }
    for (const entity of ['Capability', 'CapabilityAdapter', 'CapabilityRoute', 'ManualTask']) {
      expect(schema.GalaxyIdentity.entityTypes).toHaveProperty(entity);
    }

    // design §10.3: ManualTask joins both orchestration actions (reads under
    // viewOrchestrationData; completion under orchestrationCommand).
    expect(actions.orchestrationCommand.appliesTo.principalTypes).toEqual(['User']);
    expect(actions.orchestrationCommand.appliesTo.resourceTypes).toEqual([
      'ProcessFlow',
      'PlanItem',
      'FalloutTask',
      'ManualTask',
    ]);
    expect(actions.viewOrchestrationData.appliesTo.principalTypes).toEqual(['User']);
    expect(actions.viewOrchestrationData.appliesTo.resourceTypes).toEqual([
      'ProcessFlow',
      'PlanItem',
      'FalloutTask',
      'OrderStatus',
      'ManualTask',
    ]);
  });

  test('the two exact name/capabilityRouting* integrationEngineer role statements match design §10.2', () => {
    const statements = cedarPolicyStatements(synthIdentity());
    expect(statements['name/capabilityRoutingManage']).toBe(
      'permit(principal, action == GalaxyIdentity::Action::"manageCapabilityRouting", resource)\n' +
        '  when { principal is User && principal.roles.contains("integrationEngineer") };',
    );
    expect(statements['name/capabilityRoutingRead']).toBe(
      'permit(principal, action in [\n' +
        '    GalaxyIdentity::Action::"viewCapabilityRouting",\n' +
        '    GalaxyIdentity::Action::"resolveCapability"\n' +
        '  ], resource)\n' +
        '  when { principal is User && principal.roles.contains("integrationEngineer") };',
    );
    // Least privilege: integrationEngineer only, never customerProjectManager
    // and never a Client (a Client has no roles; the ICA-08 User guard holds).
    for (const name of ['name/capabilityRoutingManage', 'name/capabilityRoutingRead']) {
      const statement = statements[name];
      expect(statement).toContain('principal is User');
      expect(statement).toContain('principal.roles.contains("integrationEngineer")');
      expect(statement).not.toContain('customerProjectManager');
      expect(statement).not.toContain('principal is Client');
    }
  });

  test('only the two capabilityRouting* policies mention the capability-routing actions', () => {
    const policies = synthIdentity().findResources('AWS::VerifiedPermissions::Policy');
    // Ten delivered policies plus the two additive capabilityRouting* policies
    // and add-four-date-model's setProductOrderCommitmentDateAccess, the five
    // orderRead* policies (scope-order-reads-to-assigned-customers) and the
    // five user-group permits (add-user-groups 5.1).
    expect(Object.keys(policies)).toHaveLength(23);
    const named = cedarPolicyStatements(synthIdentity());
    for (const name of Object.keys(named)) {
      expect(name).toMatch(/^name\//);
    }
    const mentioning = Object.entries(named).filter(([, statement]) =>
      /manageCapabilityRouting|viewCapabilityRouting|resolveCapability/.test(statement),
    );
    expect(mentioning.map(([name]) => name).sort()).toEqual([
      'name/capabilityRoutingManage',
      'name/capabilityRoutingRead',
    ]);
    // No client-id-pinned capability resolution grant lives in Identity (a
    // reference to the ComponentIdentities client id would close a CFN cycle).
    for (const [, statement] of Object.entries(named)) {
      expect(statement).not.toContain(ORCHESTRATION_M2M_CLIENT_ID);
    }
  });

  test('no new IAM grant, secret, function, queue, schedule or table in Identity', () => {
    const counts = resourceTypeCounts(synthIdentity());
    // Delivered counts unchanged by add-capability-registry (Cedar + schema
    // only); add-user-groups 5.1 adds five additive Cedar policies only (no new
    // IAM grant, secret, function, queue, schedule or table).
    expect(counts['AWS::VerifiedPermissions::Policy']).toBe(23);
    expect(counts['AWS::VerifiedPermissions::PolicyStore']).toBe(1);
    expect(counts['AWS::Lambda::Function']).toBe(8);
    expect(counts['AWS::IAM::Role']).toBe(8);
    expect(counts['AWS::IAM::Policy']).toBe(8);
    // No new secret, queue, schedule, table, VPC or HTTP API in this stack.
    expect(counts['AWS::SecretsManager::Secret'] ?? 0).toBe(0);
    expect(counts['AWS::SQS::Queue'] ?? 0).toBe(0);
    expect(counts['AWS::Scheduler::Schedule'] ?? 0).toBe(0);
    expect(counts['AWS::DynamoDB::Table'] ?? 0).toBe(0);
    expect(counts['AWS::EC2::VPC'] ?? 0).toBe(0);
    expect(counts['AWS::ApiGatewayV2::Api'] ?? 0).toBe(0);
    expect(counts['AWS::ApiGatewayV2::Stage'] ?? 0).toBe(0);
  });
});

describe('IntegrationHub stack — orchestrationCapabilityResolution named-Client policy (V-11, design §10.2)', () => {
  test('present prop: exactly one name/orchestrationCapabilityResolution policy with the exact named-Client text', () => {
    const policies = synthIntegrationHubWithOrchestration().findResources(
      'AWS::VerifiedPermissions::Policy',
    );
    const matches = Object.entries(policies).filter(
      ([, policy]) =>
        ((policy.Properties as CedarPolicyProps).Name ?? '') ===
        'name/orchestrationCapabilityResolution',
    );
    expect(matches).toHaveLength(1);
    const [logicalId, policy] = matches[0];
    const props = policy.Properties as CedarPolicyProps;
    // Additive policy in the EXISTING policy store (no new store).
    expect(props.PolicyStoreId).toBe('policy-store-id-1234');
    // Exact Cedar text (design §10.2): a named-Client permit only.
    expect(props.Definition?.Static?.Statement).toBe(
      `permit(principal == Client::"${ORCHESTRATION_M2M_CLIENT_ID}", ` +
        'action == GalaxyIdentity::Action::"resolveCapability", resource);',
    );
    const statement = props.Definition?.Static?.Statement ?? '';
    // Never a blanket Client/User permit and never another M2M client id.
    expect(statement).not.toContain('principal is Client');
    expect(statement).not.toContain('principal is User');
    expect(statement).not.toContain(INVENTORY_SYNC_M2M_CLIENT_ID);
    expect(statement).not.toContain(INTEGRATION_HUB_PUBLISHER_CLIENT_ID);
    // The policy consumes the literal stack prop (no cross-stack token /
    // Fn::ImportValue), so it adds no CFN cycle edge (board m-1333).
    expect(JSON.stringify(policy)).not.toContain('Fn::ImportValue');
    expect(logicalId).toBe('OrchestrationCapabilityResolution');
  });

  test('absent prop: no orchestrationCapabilityResolution policy and no resolveCapability mention', () => {
    const named = cedarPolicyStatements(synthIntegrationHubAbsent());
    // Only the delivered publish binding exists when the prop is absent.
    expect(Object.keys(named).sort()).toEqual(['name/integrationHubPublishBinding']);
    for (const statement of Object.values(named)) {
      expect(statement).not.toContain('resolveCapability');
      expect(statement).not.toContain(ORCHESTRATION_M2M_CLIENT_ID);
    }
    const policies = synthIntegrationHubAbsent().findResources(
      'AWS::VerifiedPermissions::Policy',
    );
    expect(Object.keys(policies)).toHaveLength(1);
  });

  test('the named-Client policy is the only resolveCapability statement; the publish binding is unchanged', () => {
    const absent = cedarPolicyStatements(synthIntegrationHubAbsent());
    const present = cedarPolicyStatements(synthIntegrationHubWithOrchestration());
    expect(Object.keys(present).sort()).toEqual([
      'name/integrationHubPublishBinding',
      'name/orchestrationCapabilityResolution',
    ]);
    expect(present['name/integrationHubPublishBinding']).toBe(
      absent['name/integrationHubPublishBinding'],
    );
    for (const [name, statement] of Object.entries(present)) {
      if (statement.includes('resolveCapability')) {
        expect(name).toBe('name/orchestrationCapabilityResolution');
      }
      expect(statement).not.toContain('principal is Client');
      expect(statement).not.toContain('principal is User');
    }
  });

  test('no new secret, function, queue, schedule, table or IAM grant beyond the delivered orchestration seed', () => {
    const absentCounts = resourceTypeCounts(synthIntegrationHubAbsent());
    const presentCounts = resourceTypeCounts(synthIntegrationHubWithOrchestration());

    // Delivered hub baseline (prop-absent path) unchanged by this change.
    expect(absentCounts['AWS::VerifiedPermissions::Policy']).toBe(1);
    expect(absentCounts['AWS::Lambda::Function']).toBe(6);
    expect(absentCounts['AWS::IAM::Role']).toBe(8);
    expect(absentCounts['AWS::IAM::Policy']).toBe(7);
    expect(absentCounts['AWS::Scheduler::Schedule']).toBe(2);
    expect(absentCounts['AWS::DynamoDB::Table']).toBe(2);
    expect(absentCounts['AWS::S3::Bucket']).toBe(1);
    expect(absentCounts['AWS::ApiGatewayV2::Api']).toBe(1);
    expect(absentCounts['AWS::ApiGatewayV2::Stage']).toBe(1);
    expect(absentCounts['AWS::SecretsManager::Secret'] ?? 0).toBe(0);
    expect(absentCounts['AWS::SQS::Queue'] ?? 0).toBe(0);
    expect(absentCounts['AWS::EC2::VPC'] ?? 0).toBe(0);

    // With orchestrationM2mClientId set, the ONLY delta is the delivered
    // add-orchestration hub_caller durable seed (2 IAM policies/roles/2
    // Lambdas/1 log group/1 custom resource) PLUS the single new Verified
    // Permissions policy from task 1.8 — no new secret, queue, schedule,
    // table, bucket, API or other grant.
    expect(resourceTypeDelta(absentCounts, presentCounts)).toEqual({
      'AWS::VerifiedPermissions::Policy': 1,
      'AWS::IAM::Policy': 2,
      'AWS::IAM::Role': 2,
      'AWS::Lambda::Function': 2,
      'AWS::Logs::LogGroup': 1,
      'Custom::GalaxyOrchestrationHubCallerSeed': 1,
    });
    expect(presentCounts['AWS::SecretsManager::Secret'] ?? 0).toBe(0);
    expect(presentCounts['AWS::SQS::Queue'] ?? 0).toBe(0);
    expect(presentCounts['AWS::EC2::VPC'] ?? 0).toBe(0);
  });
});

describe('Orchestration stack — GALAXY_HUB_URL wiring and unchanged resources (V-11, design §11)', () => {
  test('router and coordinator gain GALAXY_HUB_URL = hubUrl; plan-item already has it and its env is unchanged', () => {
    const template = synthOrchestration();
    const router = functionByHandler(template, 'orchestration.router.handler');
    const coordinator = functionByHandler(template, 'orchestration.coordinator.handler');
    const planItem = functionByHandler(template, 'orchestration.item_execution.handler');

    expect(router.env.GALAXY_HUB_URL).toBe(HUB_URL);
    expect(coordinator.env.GALAXY_HUB_URL).toBe(HUB_URL);
    expect(planItem.env.GALAXY_HUB_URL).toBe(HUB_URL);

    // The full env key sets pin that GALAXY_HUB_URL is the ONLY added env var
    // on router/coordinator and that the plan-item env is unchanged by task 1.9
    // (SCHEDULING_DEFAULTS_* and the router's product-ordering read base are
    // add-four-date-model's).
    expect(Object.keys(router.env).sort()).toEqual(
      [
        'GALAXY_AUTH_AUDIENCE',
        'GALAXY_AUTH_ISSUER',
        'GALAXY_AUTH_JWKS_URL',
        'GALAXY_AUTH_TOKEN_ENDPOINT',
        'GALAXY_DSQL_HOST',
        'GALAXY_DSQL_REGION',
        'GALAXY_DSQL_USER',
        'GALAXY_HUB_PUBLISH_URL',
        'GALAXY_HUB_URL',
        'GALAXY_M2M_CLIENT_ID',
        'GALAXY_M2M_SECRET_NAME',
        'GALAXY_PRODUCT_ORDERING_API_URL',
        'GALAXY_SERVICE_CATALOG_API_URL',
        'GALAXY_SERVICE_ORDERING_API_URL',
        'GALAXY_VP_POLICY_STORE_ID',
        'IDEMPOTENCY_TABLE_NAME',
        'POWERTOOLS_METRICS_NAMESPACE',
        'SCHEDULING_DEFAULTS_PARAMETER',
        'SCHEDULING_DEFAULTS_TTL_SECONDS',
      ].sort(),
    );
    expect(Object.keys(coordinator.env).sort()).toEqual(
      [
        'GALAXY_AUTH_TOKEN_ENDPOINT',
        'GALAXY_DEDUPE_TABLE',
        'GALAXY_DSQL_HOST',
        'GALAXY_DSQL_REGION',
        'GALAXY_DSQL_USER',
        'GALAXY_HUB_PUBLISH_URL',
        'GALAXY_HUB_URL',
        'GALAXY_M2M_CLIENT_ID',
        'GALAXY_M2M_SECRET_NAME',
        'GALAXY_PLAN_ITEM_FUNCTION_ARN',
        'GALAXY_PRODUCT_ORDERING_API_URL',
        'GALAXY_SERVICE_CATALOG_API_URL',
        'GALAXY_SERVICE_ORDERING_API_URL',
        'IDEMPOTENCY_TABLE_NAME',
        'POWERTOOLS_METRICS_NAMESPACE',
        'SCHEDULING_DEFAULTS_PARAMETER',
        'SCHEDULING_DEFAULTS_TTL_SECONDS',
      ].sort(),
    );
    expect(Object.keys(planItem.env).sort()).toEqual(
      [
        'GALAXY_AUTH_TOKEN_ENDPOINT',
        'GALAXY_DSQL_HOST',
        'GALAXY_DSQL_REGION',
        'GALAXY_DSQL_USER',
        'GALAXY_HUB_PUBLISH_URL',
        'GALAXY_HUB_URL',
        'GALAXY_M2M_CLIENT_ID',
        'GALAXY_M2M_SECRET_NAME',
        'GALAXY_ROLLOVER_MARGIN_DAYS',
        'GALAXY_SERVICE_CATALOG_API_URL',
        'GALAXY_SERVICE_ORDERING_API_URL',
        'POWERTOOLS_METRICS_NAMESPACE',
      ].sort(),
    );
    // Delivered plan-item env values stay pinned (unchanged by this change).
    expect(planItem.env.GALAXY_DSQL_HOST).toBe('cluster-endpoint.example');
    expect(planItem.env.GALAXY_M2M_CLIENT_ID).toBe(ORCHESTRATION_M2M_CLIENT_ID);
    expect(planItem.env.GALAXY_ROLLOVER_MARGIN_DAYS).toBe('7');
    expect(planItem.env.GALAXY_SERVICE_CATALOG_API_URL).toBe(
      `${SERVICE_CATALOG_API_URL}/tmf-api/serviceCatalogManagement/v5`,
    );
  });

  test('GALAXY_HUB_URL appears only on the router, coordinator and plan-item functions', () => {
    const withHubUrl = lambdaFunctions(synthOrchestration())
      .filter((fn) => Object.prototype.hasOwnProperty.call(fn.env, 'GALAXY_HUB_URL'))
      .map((fn) => fn.handler)
      .sort();
    expect(withHubUrl).toEqual([
      'orchestration.coordinator.handler',
      'orchestration.item_execution.handler',
      'orchestration.router.handler',
    ]);
    // Sweeper, warm-up, migration and hub-registration functions do not carry it.
    for (const handler of [
      'orchestration.sweeper.handler',
      'galaxy_orchestration_warmup.handler.lambda_handler',
      'galaxy_orchestration_migrations.handler.lambda_handler',
      'galaxy_orchestration_hub_registration.handler.lambda_handler',
    ]) {
      expect(functionByHandler(synthOrchestration(), handler).env.GALAXY_HUB_URL).toBeUndefined();
    }
  });

  test('no new IAM grant: the delivered role action sets are unchanged', () => {
    const sets = iamPolicyActionSets(synthOrchestration());
    // Eleven delivered IAM policies plus add-four-date-model's seed function
    // and its provider (this change adds no policy or role).
    expect(Object.keys(sets)).toHaveLength(13);

    const expected: Record<string, string[]> = {
      PlanItemFunctionExecutionRole: [
        'dsql:DbConnect',
        'dsql:DbConnectAdmin',
        'lambda:InvokeFunction',
        'secretsmanager:GetSecretValue',
      ],
      RouterFunctionExecutionRole: [
        'dsql:DbConnect',
        'dsql:DbConnectAdmin',
        'dynamodb:ConditionCheckItem',
        'dynamodb:DeleteItem',
        'dynamodb:GetItem',
        'dynamodb:PutItem',
        'dynamodb:UpdateItem',
        'lambda:SendDurableExecutionCallbackFailure',
        'lambda:SendDurableExecutionCallbackSuccess',
        'secretsmanager:GetSecretValue',
        'ssm:GetParameter',
        'verifiedpermissions:IsAuthorized',
      ],
      CoordinatorFunctionExecutionRole: [
        'dsql:DbConnect',
        'dsql:DbConnectAdmin',
        'dynamodb:ConditionCheckItem',
        'dynamodb:DeleteItem',
        'dynamodb:GetItem',
        'dynamodb:PutItem',
        'dynamodb:UpdateItem',
        'lambda:InvokeFunction',
        'lambda:SendDurableExecutionCallbackFailure',
        'lambda:SendDurableExecutionCallbackSuccess',
        'secretsmanager:GetSecretValue',
        'sqs:ChangeMessageVisibility',
        'sqs:DeleteMessage',
        'sqs:GetQueueAttributes',
        'sqs:GetQueueUrl',
        'sqs:ReceiveMessage',
        'ssm:GetParameter',
      ],
      SweeperFunctionExecutionRole: [
        'dsql:DbConnect',
        'dsql:DbConnectAdmin',
        'lambda:InvokeFunction',
        'secretsmanager:GetSecretValue',
        'ssm:GetParameter',
      ],
      WarmupFunctionExecutionRole: ['lambda:InvokeFunction'],
      MigrationFunctionExecutionRole: ['dsql:DbConnect', 'dsql:DbConnectAdmin'],
      HubRegistrationFunctionExecutionRole: ['secretsmanager:GetSecretValue'],
      WarmupProviderframeworkonEventServiceRole: [
        'lambda:GetFunction',
        'lambda:InvokeFunction',
      ],
      MigrationProviderframeworkonEventServiceRole: [
        'lambda:GetFunction',
        'lambda:InvokeFunction',
      ],
      HubRegistrationProviderframeworkonEventServiceRole: [
        'lambda:GetFunction',
        'lambda:InvokeFunction',
      ],
      SchedulingDefaultsSeedFunctionExecutionRole: [
        'ssm:DeleteParameter',
        'ssm:GetParameter',
        'ssm:PutParameter',
      ],
      SchedulingDefaultsSeedProviderframeworkonEventServiceRole: [
        'lambda:GetFunction',
        'lambda:InvokeFunction',
      ],
      SchedulerRoleForTarget: ['lambda:InvokeFunction'],
    };

    for (const [fragment, expectedActions] of Object.entries(expected)) {
      const matches = Object.entries(sets).filter(([id]) => id.includes(fragment));
      expect(matches).toHaveLength(1);
      expect(matches[0][1]).toEqual(expectedActions);
    }
    // The router holds no lambda:InvokeFunction (control callbacks only) and
    // the coordinator's callback grants stay pinned to the plan-item ARN.
    const routerId = Object.keys(sets).find((id) => id.includes('RouterFunctionExecutionRole'));
    expect(routerId).toBeDefined();
    expect(sets[routerId!]).not.toContain('lambda:InvokeFunction');
  });

  test('no new secret, function, queue, schedule, table or Cedar policy in Orchestration', () => {
    const counts = resourceTypeCounts(synthOrchestration());
    // Counts unchanged by this change (two GALAXY_HUB_URL env entries only);
    // the two extra functions, roles and policies are add-four-date-model's
    // scheduling-defaults seed and its provider.
    expect(counts['AWS::VerifiedPermissions::Policy']).toBe(5);
    expect(counts['AWS::Lambda::Function']).toBe(12);
    expect(counts['AWS::Lambda::Version']).toBe(1);
    expect(counts['AWS::Lambda::Alias']).toBe(1);
    expect(counts['AWS::Lambda::EventSourceMapping']).toBe(3);
    expect(counts['AWS::IAM::Role']).toBe(13);
    expect(counts['AWS::IAM::Policy']).toBe(13);
    expect(counts['AWS::SQS::Queue']).toBe(6);
    expect(counts['AWS::Scheduler::Schedule']).toBe(1);
    expect(counts['AWS::ApiGatewayV2::Api']).toBe(1);
    expect(counts['AWS::ApiGatewayV2::Stage']).toBe(1);
    expect(counts['AWS::ApiGatewayV2::Route']).toBe(1);
    // No new secret, DynamoDB table, S3 bucket or VPC.
    expect(counts['AWS::SecretsManager::Secret'] ?? 0).toBe(0);
    expect(counts['AWS::DynamoDB::Table'] ?? 0).toBe(0);
    expect(counts['AWS::S3::Bucket'] ?? 0).toBe(0);
    expect(counts['AWS::EC2::VPC'] ?? 0).toBe(0);
    // No capability-routing policy was added to this stack (manual-task reads
    // ride viewOrchestrationData and completion rides orchestrationCommand).
    for (const statement of Object.values(
      cedarPolicyStatements(synthOrchestration()) as Record<string, string>,
    )) {
      expect(statement).not.toContain('resolveCapability');
    }
  });
});

describe('HTTP API access-log format stays jsonWithStandardFields (I-5, V-11)', () => {
  const expectedFormat = AccessLogFormat.jsonWithStandardFields().toString();

  test('the standard format logs no query string (resolution context values stay out of logs)', () => {
    expect(expectedFormat).toContain('"requestId":"$context.requestId"');
    expect(expectedFormat).toContain('"httpMethod":"$context.httpMethod"');
    expect(expectedFormat.toLocaleLowerCase()).not.toContain('querystring');
  });

  test('IntegrationHub (prop present and absent) and Orchestration stages use exactly that format', () => {
    for (const template of [
      synthIntegrationHubAbsent(),
      synthIntegrationHubWithOrchestration(),
      synthOrchestration(),
    ]) {
      const formats = stageAccessLogFormats(template);
      expect(formats).toHaveLength(1);
      expect(formats[0]).toBe(expectedFormat);
      expect(formats[0].toLocaleLowerCase()).not.toContain('querystring');
    }
  });
});
