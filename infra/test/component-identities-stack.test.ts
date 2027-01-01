import * as fs from 'node:fs';
import * as os from 'node:os';
import * as path from 'node:path';
import * as cdk from 'aws-cdk-lib';
import { Template } from 'aws-cdk-lib/assertions';
import { ComponentIdentitiesStack } from '../lib/component-identities-stack';

/**
 * Component-identities stack tests (ADR-0004, deploy-fix for board m-0076).
 * The stack is instantiated with the Identity outputs it consumes (user pool
 * id/arn), then asserted via Template.fromStack. Synth stages the
 * m2m-provisioner Lambda asset (uv local bundling), so the template is
 * synthesized once in `beforeAll` and reused.
 *
 * Coverage:
 *  - the registry provisions the product-catalog publisher client via
 *    `Custom::GalaxyComponentM2MClient` with the dedicated client name +
 *    secret path + user pool id (get-or-create by client name — it ADOPTS the
 *    already-deployed client);
 *  - the outputs: `PublisherClientIds` (the component→client-id map),
 *    `ComponentM2mClientIdList` (comma-joined, consumed by EventHub's audience),
 *    `SimulatorClientIds` and `AgentRuntimeClientId`;
 *  - the provisioner IAM: cognito-idp client-management + secretsmanager scoped
 *    to the registry's secret paths; NO Verified Permissions / DSQL / DynamoDB;
 *  - the public properties (productCatalogClientId, componentM2mClientIdList,
 *    agentRuntimeClientId) are deploy-time tokens;
 *  - add-agent-runtime-and-mcp-gateway task 1.4: the agent-runtime runtime M2M
 *    client is provisioned in the non-publishing `RUNTIME_REGISTRY`; its client
 *    id is absent from `ComponentM2mClientIdList` (H-7 / E-3 — it never joins
 *    the hub audience) and its secret path is covered by the provisioner grant.
 */

let cachedTemplate: Template | undefined;
let cachedStack: ComponentIdentitiesStack | undefined;

function synthComponentIdentities(): { template: Template; stack: ComponentIdentitiesStack } {
  if (cachedTemplate && cachedStack) {
    return { template: cachedTemplate, stack: cachedStack };
  }
  const app = new cdk.App({
    outdir: fs.mkdtempSync(path.join(os.tmpdir(), 'galaxy-component-identities-test-')),
  });
  cdk.Tags.of(app).add('project', 'galaxy');
  cdk.Tags.of(app).add('env', 'dev');
  const stack = new ComponentIdentitiesStack(app, 'Galaxy-dev-ComponentIdentities', {
    env: { account: '123456789012', region: 'us-east-2' },
    userPoolId: 'user-pool-id-1234',
    userPoolArn: 'arn:aws:cognito-idp:us-east-2:123456789012:userpool/user-pool-id-1234',
  });
  cachedTemplate = Template.fromStack(stack);
  cachedStack = stack;
  return { template: cachedTemplate, stack: cachedStack };
}

// The m2m-provisioner Lambda bundles with uv; a cold cache can be slow.
beforeAll(() => {
  synthComponentIdentities();
}, 300_000);

/** All IAM policy documents in the stack (as strings). */
function iamPolicyDocuments(): string[] {
  const policies = synthComponentIdentities().template.findResources('AWS::IAM::Policy');
  return Object.values(policies).map((p) =>
    JSON.stringify((p.Properties as { PolicyDocument?: unknown }).PolicyDocument),
  );
}

describe('ComponentIdentitiesStack — registry (ADR-0004)', () => {
  test('the product-catalog publisher client is provisioned via Custom::GalaxyComponentM2MClient', () => {
    synthComponentIdentities().template.hasResourceProperties('Custom::GalaxyComponentM2MClient', {
      ClientName: 'galaxy-dev-product-catalog-m2m',
      SecretName: 'galaxy/dev/product-catalog/m2m-client-secret',
      UserPoolId: 'user-pool-id-1234',
    });
  });

  test('the provisioner reuses the delivered m2m-provisioner asset', () => {
    const functions = synthComponentIdentities().template.findResources('AWS::Lambda::Function');
    const handlers = Object.values(functions).map(
      (f) => (f.Properties as { Handler?: string }).Handler ?? '',
    );
    expect(handlers).toContain('galaxy_m2m_provisioner.handler.lambda_handler');
  });

  test('the service-catalog publisher client is provisioned (add-service-catalog 6.1)', () => {
    synthComponentIdentities().template.hasResourceProperties('Custom::GalaxyComponentM2MClient', {
      ClientName: 'galaxy-dev-service-catalog-m2m',
      SecretName: 'galaxy/dev/service-catalog/m2m-client-secret',
      UserPoolId: 'user-pool-id-1234',
    });
    expect(synthComponentIdentities().stack.serviceCatalogClientId).not.toBe('');
  });

  test('the product-ordering publisher client is provisioned (add-product-ordering 7.1)', () => {
    // Additive registry entry (design › Migration Plan 1): its client id joins
    // the hub's GALAXY_AUTH_AUDIENCE automatically and is consumed by
    // Galaxy-dev-ProductOrdering + Galaxy-dev-ProductCatalog's audience.
    synthComponentIdentities().template.hasResourceProperties('Custom::GalaxyComponentM2MClient', {
      ClientName: 'galaxy-dev-product-ordering-m2m',
      SecretName: 'galaxy/dev/product-ordering/m2m-client-secret',
      UserPoolId: 'user-pool-id-1234',
    });
    expect(synthComponentIdentities().stack.productOrderingClientId).not.toBe('');
  });

  test('the service-ordering publisher client is provisioned (add-service-ordering 7.1)', () => {
    // Additive registry entry (design › Migration Plan 1): its client id joins
    // the hub's GALAXY_AUTH_AUDIENCE automatically and is consumed by
    // Galaxy-dev-ServiceOrdering (GALAXY_M2M_CLIENT_ID + the three Cedar
    // policy interpolations) and by Galaxy-dev-ProductOrdering +
    // Galaxy-dev-ServiceCatalog's audience (D3/D4/ADR-0015).
    synthComponentIdentities().template.hasResourceProperties('Custom::GalaxyComponentM2MClient', {
      ClientName: 'galaxy-dev-service-ordering-m2m',
      SecretName: 'galaxy/dev/service-ordering/m2m-client-secret',
      UserPoolId: 'user-pool-id-1234',
    });
    expect(synthComponentIdentities().stack.serviceOrderingClientId).not.toBe('');
  });

  test('the cpq-simulator client is provisioned via the SIMULATOR_REGISTRY (add-cpq-simulator 6.1)', () => {
    synthComponentIdentities().template.hasResourceProperties('Custom::GalaxyComponentM2MClient', {
      ClientName: 'galaxy-dev-cpq-simulator-m2m',
      SecretName: 'galaxy/dev/cpq-simulator/m2m-client-secret',
      UserPoolId: 'user-pool-id-1234',
    });
    expect(synthComponentIdentities().stack.cpqSimulatorClientId).not.toBe('');
  });

  test('the party-account publisher client is provisioned (add-party-account 8.1)', () => {
    // Additive registry entry (design › D9 / Migration Plan 0): its client id
    // joins the hub's GALAXY_AUTH_AUDIENCE automatically and is consumed by
    // Galaxy-dev-PartyAccount (GALAXY_M2M_CLIENT_ID + the
    // partyAccountPublishBinding interpolation).
    synthComponentIdentities().template.hasResourceProperties('Custom::GalaxyComponentM2MClient', {
      ClientName: 'galaxy-dev-party-account-m2m',
      SecretName: 'galaxy/dev/party-account/m2m-client-secret',
      UserPoolId: 'user-pool-id-1234',
    });
    expect(synthComponentIdentities().stack.partyAccountClientId).not.toBe('');
  });

  test('the inventory-sync publisher client is provisioned (add-inventory-sync 8.1)', () => {
    // Additive registry entry (design › Migration Plan 1): its client id joins
    // the hub's GALAXY_AUTH_AUDIENCE automatically and is consumed by
    // Galaxy-dev-InventorySync (GALAXY_M2M_CLIENT_ID + the
    // inventorySyncPublishBinding interpolation + the submitInventoryUpdate
    // cedar pin).
    synthComponentIdentities().template.hasResourceProperties('Custom::GalaxyComponentM2MClient', {
      ClientName: 'galaxy-dev-inventory-sync-m2m',
      SecretName: 'galaxy/dev/inventory-sync/m2m-client-secret',
      UserPoolId: 'user-pool-id-1234',
    });
    expect(synthComponentIdentities().stack.inventorySyncClientId).not.toBe('');
  });

  test('the project-management publisher client is provisioned (add-project-management-core 7.1)', () => {
    // Additive registry entry (design › Migration Plan 3): its client id joins
    // the hub's GALAXY_AUTH_AUDIENCE automatically (ADR-0004) and is consumed
    // by Galaxy-dev-ProjectManagement (GALAXY_M2M_CLIENT_ID + the
    // projectManagementPublishBinding interpolation + the
    // projectManagementRegisterHub grant — T8).
    synthComponentIdentities().template.hasResourceProperties('Custom::GalaxyComponentM2MClient', {
      ClientName: 'galaxy-dev-project-management-m2m',
      SecretName: 'galaxy/dev/project-management/m2m-client-secret',
      UserPoolId: 'user-pool-id-1234',
    });
    expect(synthComponentIdentities().stack.projectManagementClientId).not.toBe('');
  });

  test('the billing-bridge publisher client is provisioned (add-nrm-simulator-and-billing-bridge 8.1)', () => {
    // Additive registry entry (design › §10): its client id joins the hub's
    // GALAXY_AUTH_AUDIENCE automatically and is consumed by
    // Galaxy-dev-BillingBridge (GALAXY_M2M_CLIENT_ID + the
    // billingBridgePublishBinding interpolation + the billingViewRegistry
    // grant — D4).
    synthComponentIdentities().template.hasResourceProperties('Custom::GalaxyComponentM2MClient', {
      ClientName: 'galaxy-dev-billing-bridge-m2m',
      SecretName: 'galaxy/dev/billing-bridge/m2m-client-secret',
      UserPoolId: 'user-pool-id-1234',
    });
    expect(synthComponentIdentities().stack.billingBridgeClientId).not.toBe('');
  });

  test('the model-registry publisher client is provisioned (add-model-registry 6.1)', () => {
    // Additive registry entry (design › Migration Plan step 2): its client id
    // joins the hub's GALAXY_AUTH_AUDIENCE automatically (ADR-0004) and is
    // consumed by Galaxy-dev-ModelRegistry (GALAXY_M2M_CLIENT_ID + the
    // modelRegistryPublishBinding interpolation).
    synthComponentIdentities().template.hasResourceProperties('Custom::GalaxyComponentM2MClient', {
      ClientName: 'galaxy-dev-model-registry-m2m',
      SecretName: 'galaxy/dev/model-registry/m2m-client-secret',
      UserPoolId: 'user-pool-id-1234',
    });
    expect(synthComponentIdentities().stack.modelRegistryClientId).not.toBe('');
  });

  test('the orchestration publisher client is provisioned (add-orchestration 7.1)', () => {
    // Additive registry entry (design › Migration Plan 3): its client id
    // joins the hub's GALAXY_AUTH_AUDIENCE automatically (ADR-0004) and is
    // consumed by Galaxy-dev-Orchestration (GALAXY_M2M_CLIENT_ID + the
    // orchestrationRegisterHub / orchestrationPublishBinding interpolations +
    // the two named-Client report grants — TM-ORCH-05) and by
    // Galaxy-dev-IntegrationHub (the seam audience gate + the hub_caller
    // durable-mode seed row).
    synthComponentIdentities().template.hasResourceProperties('Custom::GalaxyComponentM2MClient', {
      ClientName: 'galaxy-dev-orchestration-m2m',
      SecretName: 'galaxy/dev/orchestration/m2m-client-secret',
      UserPoolId: 'user-pool-id-1234',
    });
    expect(synthComponentIdentities().stack.orchestrationClientId).not.toBe('');
  });

  test('the integration-hub publisher client is provisioned (add-appointment-flowback 8.1)', () => {
    // Additive registry entry (design › Security and IAM › item 1): the hub
    // becomes an event producer for the first time (the notification ingress).
    // Its client id joins the hub's GALAXY_AUTH_AUDIENCE automatically (the
    // whole-registry derivation — no event-hub prop change) and is consumed by
    // Galaxy-dev-IntegrationHub (GALAXY_M2M_CLIENT_ID + the
    // integrationHubPublishBinding interpolation).
    synthComponentIdentities().template.hasResourceProperties('Custom::GalaxyComponentM2MClient', {
      ClientName: 'galaxy-dev-integration-hub-m2m',
      SecretName: 'galaxy/dev/integration-hub/m2m-client-secret',
      UserPoolId: 'user-pool-id-1234',
    });
    expect(synthComponentIdentities().stack.integrationHubClientId).not.toBe('');
  });

  test('the agent-runtime runtime M2M client is provisioned in the non-publishing RUNTIME_REGISTRY (task 1.4)', () => {
    // add-agent-runtime-and-mcp-gateway task 1.4 (design › Runtime M2M identity
    // placement, D5): one read-only runtime identity, provisioned by the
    // delivered m2m-provisioner (get-or-create by client name; the secret is
    // written straight to Secrets Manager, never returned to CloudFormation).
    synthComponentIdentities().template.hasResourceProperties('Custom::GalaxyComponentM2MClient', {
      ClientName: 'galaxy-dev-agent-runtime-m2m',
      SecretName: 'galaxy/dev/agent-runtime/m2m-client-secret',
      UserPoolId: 'user-pool-id-1234',
    });
    expect(synthComponentIdentities().stack.agentRuntimeClientId).not.toBe('');
  });

  test('the stack has exactly fourteen registry entries (product-catalog, service-catalog, product-ordering, service-ordering, party-account, inventory-sync, project-management, model-registry, billing-bridge, orchestration, integration-hub, notifications, cpq-simulator, agent-runtime)', () => {
    const resources = synthComponentIdentities().template.findResources(
      'Custom::GalaxyComponentM2MClient',
    );
    expect(Object.keys(resources)).toHaveLength(14);
  });

  test('all thirteen publisher and simulator client ids join the PublisherClientIds and SimulatorClientIds maps (the runtime client joins neither)', () => {
    const outputs = JSON.stringify(synthComponentIdentities().template.toJSON().Outputs);
    expect(outputs).toContain('service-catalog');
    expect(outputs).toContain('product-ordering');
    expect(outputs).toContain('party-account');
    expect(outputs).toContain('service-ordering');
    expect(outputs).toContain('inventory-sync');
    expect(outputs).toContain('project-management');
    expect(outputs).toContain('billing-bridge');
    expect(outputs).toContain('model-registry');
    expect(outputs).toContain('orchestration');
    expect(outputs).toContain('integration-hub');
    expect(outputs).toContain('notifications');
    expect(outputs).toContain('cpq-simulator');
    expect(outputs).toContain('M2MClientservicecatalog');
    expect(outputs).toContain('M2MClientproductcatalog');
    expect(outputs).toContain('M2MClientproductordering');
    expect(outputs).toContain('M2MClientpartyaccount');
    expect(outputs).toContain('M2MClientserviceordering');
    expect(outputs).toContain('M2MClientinventorysync');
    expect(outputs).toContain('M2MClientprojectmanagement');
    expect(outputs).toContain('M2MClientbillingbridge');
    expect(outputs).toContain('M2MClientmodelregistry');
    expect(outputs).toContain('M2MClientorchestration');
    expect(outputs).toContain('M2MClientintegrationhub');
    expect(outputs).toContain('M2MClientnotifications');
    expect(outputs).toContain('M2MClientcpqsimulator');
    expect(outputs).toContain('SimulatorClientIds');
    // The runtime M2M client is in neither the publisher nor the simulator
    // map (task 1.4: RUNTIME_REGISTRY is non-publishing and non-simulator).
    const maps = synthComponentIdentities().template.toJSON().Outputs as Record<
      string,
      { Value?: unknown }
    >;
    expect(JSON.stringify(maps['PublisherClientIds']?.Value ?? {})).not.toContain('agent-runtime');
    expect(JSON.stringify(maps['SimulatorClientIds']?.Value ?? {})).not.toContain('agent-runtime');
  });

  test('the hub audience list does NOT contain the simulator client id (HLD D10) and NOT the runtime client id (task 1.4, H-7/E-3)', () => {
    // The simulator publishes nothing, so its client id must NOT be folded
    // into the hub's GALAXY_AUTH_AUDIENCE. The ComponentM2mClientIdList
    // output is an Fn::Join over the PUBLISHER_REGISTRY client ids only;
    // assert it references neither the cpq-simulator custom resource nor its
    // client name.
    const outputs = synthComponentIdentities().template.toJSON().Outputs as Record<
      string,
      { Value?: unknown }
    >;
    const audienceJson = JSON.stringify(outputs['ComponentM2mClientIdList']?.Value ?? {});
    // The audience list references the eleven publisher resources only.
    expect(audienceJson).toContain('M2MClientproductcatalog');
    expect(audienceJson).toContain('M2MClientservicecatalog');
    expect(audienceJson).toContain('M2MClientproductordering');
    expect(audienceJson).toContain('M2MClientpartyaccount');
    expect(audienceJson).toContain('M2MClientserviceordering');
    expect(audienceJson).toContain('M2MClientinventorysync');
    expect(audienceJson).toContain('M2MClientprojectmanagement');
    expect(audienceJson).toContain('M2MClientbillingbridge');
    expect(audienceJson).toContain('M2MClientmodelregistry');
    expect(audienceJson).toContain('M2MClientorchestration');
    // add-appointment-flowback 8.1: the integration-hub publisher joins the
    // audience automatically (the whole-registry derivation — the m-1252
    // lesson: the hub's publish tokens pass the event-hub audience check with
    // no event-hub prop change).
    expect(audienceJson).toContain('M2MClientintegrationhub');
    // ... and NOT the simulator resource.
    expect(audienceJson).not.toContain('M2MClientcpqsimulator');
    expect(audienceJson).not.toContain('cpq-simulator');
    // add-agent-runtime-and-mcp-gateway task 1.4 (H-7/E-3): the runtime M2M
    // client is in the non-publishing RUNTIME_REGISTRY and is deliberately NOT
    // folded into the hub audience (componentM2mClientIdList derives from
    // PUBLISHER_REGISTRY only).
    expect(audienceJson).not.toContain('M2MClientagentruntime');
    expect(audienceJson).not.toContain('agent-runtime');
    // The public property is derived from PUBLISHER_REGISTRY only: it must
    // not be the simulator or the runtime identity id. (All deploy-time tokens;
    // the structural assertion above is the real guarantee.)
    const { stack } = synthComponentIdentities();
    expect(stack.componentM2mClientIdList).not.toBe(stack.cpqSimulatorClientId);
    expect(stack.componentM2mClientIdList).not.toBe(stack.agentRuntimeClientId);
  });
});

describe('ComponentIdentitiesStack — outputs', () => {
  test('PublisherClientIds, ComponentM2mClientIdList, SimulatorClientIds and AgentRuntimeClientId are the outputs', () => {
    const template = synthComponentIdentities().template.toJSON();
    const outputs = (template.Outputs ?? {}) as Record<string, { Value?: unknown }>;
    const keys = Object.keys(outputs);
    expect(keys).toHaveLength(4);
    const json = JSON.stringify(outputs);
    // The map names the product-catalog component; the list is the comma-joined ids.
    expect(json).toContain('product-catalog');
    expect(json).toContain('PublisherClientIds');
    expect(json).toContain('ComponentM2mClientIdList');
    expect(json).toContain('SimulatorClientIds');
    // add-agent-runtime-and-mcp-gateway task 1.4: the runtime M2M client id
    // output consumed by Galaxy-dev-ModelRegistry and Galaxy-dev-AgentRuntime.
    expect(json).toContain('AgentRuntimeClientId');
  });

  test('the public properties are deploy-time tokens (resolved by CloudFormation)', () => {
    const { template, stack } = synthComponentIdentities();
    // The client id is a getAttString token on the custom resource — it must
    // NOT be a plain literal (it only exists at deploy time).
    expect(stack.productCatalogClientId).not.toBe('');
    expect(stack.productOrderingClientId).not.toBe('');
    expect(stack.agentRuntimeClientId).not.toBe('');
    expect(stack.componentM2mClientIdList).not.toBe('');
    // In the synthesized template the client id renders as an Fn::GetAtt
    // reference to the custom resource (ClientId), resolved by CloudFormation.
    const json = JSON.stringify(template.toJSON().Outputs ?? {});
    expect(json).toContain('Fn::GetAtt');
    expect(json).toContain('ClientId');
  });
});

describe('ComponentIdentitiesStack — IAM (least privilege)', () => {
  test('the provisioner grants cognito-idp client management on the user pool', () => {
    const docs = iamPolicyDocuments();
    const cognito = docs.find(
      (d) =>
        d.includes('cognito-idp:CreateUserPoolClient') &&
        d.includes('arn:aws:cognito-idp:us-east-2:123456789012:userpool/user-pool-id-1234'),
    );
    expect(cognito).toBeDefined();
    expect(cognito).toContain('cognito-idp:DescribeUserPoolClient');
    expect(cognito).toContain('cognito-idp:ListUserPoolClients');
  });

  test('the provisioner grants secretsmanager scoped to the registry secret paths', () => {
    const docs = iamPolicyDocuments();
    const secrets = docs.find((d) => d.includes('secretsmanager:CreateSecret'));
    expect(secrets).toBeDefined();
    expect(secrets).toContain('secret:galaxy/dev/product-catalog/m2m-client-secret');
    expect(secrets).toContain('secret:galaxy/dev/service-catalog/m2m-client-secret');
    // add-product-ordering 7.1: the product-ordering publisher's secret path
    // joins the provisioner's scoped grant (same provisioner, whole registry).
    expect(secrets).toContain('secret:galaxy/dev/product-ordering/m2m-client-secret');
    // add-service-ordering 7.1: the service-ordering publisher's secret path
    // joins the provisioner's scoped grant (same provisioner, whole registry).
    expect(secrets).toContain('secret:galaxy/dev/service-ordering/m2m-client-secret');
    // add-cpq-simulator 6.1: the provisioner's secret-path grant covers the
    // simulator registry entry too (same provisioner, both registries).
    expect(secrets).toContain('secret:galaxy/dev/cpq-simulator/m2m-client-secret');
    // add-party-account 8.1: the party-account publisher's secret path joins
    // the provisioner's scoped grant (same provisioner, whole registry).
    expect(secrets).toContain('secret:galaxy/dev/party-account/m2m-client-secret');
    // add-inventory-sync 8.1: the inventory-sync publisher's secret path joins
    // the provisioner's scoped grant (same provisioner, whole registry).
    expect(secrets).toContain('secret:galaxy/dev/inventory-sync/m2m-client-secret');
    // add-project-management-core 7.1: the project-management publisher's
    // secret path joins the provisioner's scoped grant (same provisioner,
    // whole registry).
    expect(secrets).toContain('secret:galaxy/dev/project-management/m2m-client-secret');
    // add-model-registry 6.1: the model-registry publisher's secret path joins
    // the provisioner's scoped grant (same provisioner, whole registry).
    expect(secrets).toContain('secret:galaxy/dev/model-registry/m2m-client-secret');
    // add-nrm-simulator-and-billing-bridge 8.1: the billing-bridge publisher's
    // secret path joins the provisioner's scoped grant (same provisioner,
    // whole registry).
    expect(secrets).toContain('secret:galaxy/dev/billing-bridge/m2m-client-secret');
    // add-orchestration 7.1: the orchestration publisher's secret path joins
    // the provisioner's scoped grant (same provisioner, whole registry).
    expect(secrets).toContain('secret:galaxy/dev/orchestration/m2m-client-secret');
    // add-appointment-flowback 8.1: the integration-hub publisher's secret
    // path joins the provisioner's scoped grant (same provisioner, whole
    // registry).
    expect(secrets).toContain('secret:galaxy/dev/integration-hub/m2m-client-secret');
    // add-agent-runtime-and-mcp-gateway task 1.4 (E-11): the runtime M2M
    // client's secret path joins the provisioner's scoped grant (ALL_REGISTRY
    // = publishers + simulators + RUNTIME_REGISTRY). Name only, never a value.
    expect(secrets).toContain('secret:galaxy/dev/agent-runtime/m2m-client-secret');
    expect(secrets).toContain('secretsmanager:PutSecretValue');
    expect(secrets).toContain('secretsmanager:DescribeSecret');
  });

  test('NO Verified Permissions / DSQL / DynamoDB grants (a pure client-identity registry)', () => {
    for (const doc of iamPolicyDocuments()) {
      expect(doc).not.toContain('verifiedpermissions:');
      expect(doc).not.toContain('dsql:');
      expect(doc).not.toContain('dynamodb:');
    }
  });
});