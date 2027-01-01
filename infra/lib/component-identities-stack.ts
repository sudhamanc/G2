import * as path from 'node:path';
import * as cdk from 'aws-cdk-lib';
import * as iam from 'aws-cdk-lib/aws-iam';
import * as cr from 'aws-cdk-lib/custom-resources';
import { CfnOutput, Duration, Fn, Tags, Validations } from 'aws-cdk-lib';
import { GalaxyPythonFunction } from './constructs/galaxy-python-function';
import type { Construct } from 'constructs';

/**
 * The component-identities stack (ADR-0004, amending ADR-0003;
 * add-product-catalog deploy-fix): the **publisher-identity registry**. It
 * breaks the EventHub↔ProductCatalog M2M cycle (board m-0076): the hub's
 * `GALAXY_AUTH_AUDIENCE` must list every component publisher's dedicated M2M
 * client id, but a component stack cannot be a dependency of the hub it
 * publishes to (ProductCatalog already depends on EventHub for
 * `hubPublishUrl`). This stack is deployed AFTER Identity and BEFORE
 * EventHub, depends only on Identity (user pool id/arn), and provisions each
 * publishing component's dedicated confidential M2M client — reusing the
 * delivered `infra/lambda/m2m-provisioner` asset (get-or-create by client
 * name) — and exposes the component→client-id map.
 *
 * Deploy order: Foundation → Identity → **ComponentIdentities** → EventHub →
 * ProductCatalog. The dependency graph is acyclic:
 * `ComponentIdentities → Identity`; `EventHub → {Identity, ComponentIdentities}`;
 * `ProductCatalog → {Identity, ComponentIdentities, EventHub}`.
 *
 * The dedicated-client security model of ADR-0003 is PRESERVED: each component
 * still gets its own confidential client, its secret is written straight to
 * Secrets Manager (never CFN state/outputs/logs — the provisioner returns only
 * the client id), and the Cedar `sourceComponent` binding stays with the
 * component's own stack (this stack is a pure client-identity registry; it does
 * not need to know `sourceComponent`).
 *
 * **Migration (no duplication, no regeneration):** the provisioner is
 * get-or-create by client name and its secret step is idempotent (describe →
 * no-op if present). Provisioning with the SAME ClientName/SecretName as the
 * already-deployed `Custom::GalaxyProductCatalogM2MClient` ADOPTS the existing
 * client (`2mkkg96kbb5eg0o7rdls3mfvk2`) and its secret — no duplicate client,
 * no secret regeneration, no downtime. Removing the catalog's old custom
 * resource does NOT delete them (the provisioner's Delete is a no-op by design,
 * TM-06/T-21); the teardown runbook removes client + secret explicitly.
 *
 * Adding a future publisher (product-ordering, service-ordering, orchestration,
 * …) is one additive entry in {@link PUBLISHER_REGISTRY} + its own stack
 * consuming the client id — no cycle, no split of its stack, no touching
 * Identity.
 *
 * **Non-publishing identities:** {@link SIMULATOR_REGISTRY} holds simulator
 * clients and {@link RUNTIME_REGISTRY} holds the agent runtime's read-only
 * service identity (add-agent-runtime-and-mcp-gateway task 1.4). Neither
 * registry's client ids join the hub audience — only `PUBLISHER_REGISTRY`
 * entries are folded into `componentM2mClientIdList`.
 */
export interface ComponentIdentitiesStackProps extends cdk.StackProps {
  /** The Cognito user pool id (Identity) — the provisioner's UserPoolId. */
  readonly userPoolId: string;
  /** The Cognito user pool ARN (Identity) — IAM scope for the provisioner. */
  readonly userPoolArn: string;
}

/** One publishing component's M2M publisher identity (ADR-0004 registry). */
export interface PublisherEntry {
  /** The component that publishes (its `sourceComponent` binding value). */
  readonly component: string;
  /** The confidential Cognito client name (get-or-create key). */
  readonly clientName: string;
  /** The Secrets Manager secret path (secret written straight there). */
  readonly secretName: string;
}

/**
 * The publisher-identity registry — initially one entry (product-catalog).
 * Future publishers add one entry here; nothing else in this stack changes.
 *
 * ONLY publishing components belong here: every entry's client id is folded
 * into the hub's `GALAXY_AUTH_AUDIENCE` via {@link
 * ComponentIdentitiesStack.componentM2mClientIdList}. Client-side identities
 * (simulators acting as M2M *clients*) go in {@link SIMULATOR_REGISTRY}
 * instead — they publish nothing and must NOT gain the hub publish privilege.
 */
const PUBLISHER_REGISTRY: readonly PublisherEntry[] = [
  {
    component: 'product-catalog',
    clientName: 'galaxy-dev-product-catalog-m2m',
    secretName: 'galaxy/dev/product-catalog/m2m-client-secret',
  },
  // add-service-catalog (task 6.1; design › D8): one additive registry entry.
  // Its client id joins the hub's GALAXY_AUTH_AUDIENCE automatically (the
  // componentM2mClientIdList below is derived from the whole registry).
  {
    component: 'service-catalog',
    clientName: 'galaxy-dev-service-catalog-m2m',
    secretName: 'galaxy/dev/service-catalog/m2m-client-secret',
  },
  // add-product-ordering (task 7.1; design › Migration Plan 1): one additive
  // registry entry. Its client id joins the hub's GALAXY_AUTH_AUDIENCE
  // automatically and is CONSUMED by Galaxy-dev-ProductOrdering
  // (GALAXY_M2M_CLIENT_ID + the productOrderingPublishBinding interpolation)
  // and by Galaxy-dev-ProductCatalog (the catalog-read audience entry, D4/
  // ADR-0009 — the catalog validates product-ordering's read tokens).
  {
    component: 'product-ordering',
    clientName: 'galaxy-dev-product-ordering-m2m',
    secretName: 'galaxy/dev/product-ordering/m2m-client-secret',
  },
  // add-service-ordering (task 7.1; design › Migration Plan 1): one additive
  // registry entry. Its client id joins the hub's GALAXY_AUTH_AUDIENCE
  // automatically and is CONSUMED by Galaxy-dev-ServiceOrdering
  // (GALAXY_M2M_CLIENT_ID + the serviceOrderingCommand /
  // serviceOrderingRegisterHub / serviceOrderingPublishBinding interpolations)
  // and by Galaxy-dev-ProductOrdering + Galaxy-dev-ServiceCatalog (their
  // GALAXY_AUTH_AUDIENCE entries — D3/D4/ADR-0015: service-ordering reads
  // product orders and the service catalog with its OWN dedicated M2M token).
  {
    component: 'service-ordering',
    clientName: 'galaxy-dev-service-ordering-m2m',
    secretName: 'galaxy/dev/service-ordering/m2m-client-secret',
  },
  // add-party-account (task 8.1; design › D9): one additive registry entry.
  // Its client id joins the hub's GALAXY_AUTH_AUDIENCE automatically
  // (componentM2mClientIdList is derived from the whole registry) and is
  // CONSUMED by Galaxy-dev-PartyAccount (GALAXY_M2M_CLIENT_ID + the
  // party-account publish binding). The party simulator needs NO entry here:
  // it makes no outbound calls and publishes nothing (design › D8).
  {
    component: 'party-account',
    clientName: 'galaxy-dev-party-account-m2m',
    secretName: 'galaxy/dev/party-account/m2m-client-secret',
  },
  // add-inventory-sync (task 8.1; design › Migration Plan 1): one additive
  // registry entry. Its client id joins the hub's GALAXY_AUTH_AUDIENCE
  // automatically and is CONSUMED by Galaxy-dev-InventorySync
  // (GALAXY_M2M_CLIENT_ID + the inventorySyncPublishBinding interpolation,
  // and the submitInventoryUpdate cedar pin — the submitter system client).
  {
    component: 'inventory-sync',
    clientName: 'galaxy-dev-inventory-sync-m2m',
    secretName: 'galaxy/dev/inventory-sync/m2m-client-secret',
  },
  // add-project-management-core (task 7.1; design › Migration Plan 3): one
  // additive registry entry. Its client id joins the hub's
  // GALAXY_AUTH_AUDIENCE automatically (componentM2mClientIdList is derived
  // from the whole registry — ADR-0004) and is CONSUMED by
  // Galaxy-dev-ProjectManagement (GALAXY_M2M_CLIENT_ID + the
  // projectManagementPublishBinding interpolation, T8).
  {
    component: 'project-management',
    clientName: 'galaxy-dev-project-management-m2m',
    secretName: 'galaxy/dev/project-management/m2m-client-secret',
  },
  // add-nrm-simulator-and-billing-bridge (task 8.1; design › §10): one
  // additive registry entry. Its client id joins the hub's GALAXY_AUTH_AUDIENCE
  // automatically and is CONSUMED by Galaxy-dev-BillingBridge
  // (GALAXY_M2M_CLIENT_ID + the billingBridgePublishBinding interpolation +
  // the billingViewRegistry grant — D4: the bridge's M2M client wears three
  // hats — publisher, hub caller, registry reader — bounded by the additive
  // Cedar bindings). The NRM simulator needs NO entry in either registry: it
  // is a target (X-Api-Key auth), not a client, and publishes nothing.
  {
    component: 'billing-bridge',
    clientName: 'galaxy-dev-billing-bridge-m2m',
    secretName: 'galaxy/dev/billing-bridge/m2m-client-secret',
  },
  // add-model-registry (task 6.1; design › Migration Plan step 2): one
  // additive registry entry. Its client id joins the hub's GALAXY_AUTH_AUDIENCE
  // automatically (componentM2mClientIdList is derived from the whole
  // registry — ADR-0004) and is CONSUMED by Galaxy-dev-ModelRegistry
  // (GALAXY_M2M_CLIENT_ID + the modelRegistryPublishBinding interpolation).
  // Its secret path is also the API function's scoped GetSecretValue target
  // for the M2M token exchange (design › §10).
  {
    component: 'model-registry',
    clientName: 'galaxy-dev-model-registry-m2m',
    secretName: 'galaxy/dev/model-registry/m2m-client-secret',
  },
  // add-orchestration (task 7.1; design › Migration Plan 3): one additive
  // registry entry. Its client id joins the hub's GALAXY_AUTH_AUDIENCE
  // automatically (componentM2mClientIdList is derived from the whole
  // registry — ADR-0004) and is CONSUMED by:
  //  - Galaxy-dev-Orchestration (GALAXY_M2M_CLIENT_ID + the
  //    orchestrationRegisterHub / orchestrationPublishBinding interpolations
  //    and the two named-Client report grants — TM-ORCH-05; board m-1143:
  //    the client-id-pinned Cedar policies live in the Orchestration stack,
  //    NOT Identity — an Identity reference would close a CFN cycle);
  //  - Galaxy-dev-IntegrationHub (the seam's GALAXY_HUB_AUDIENCE_CLIENT_IDS
  //    gate + the hub_caller durable-mode seed row).
  {
    component: 'orchestration',
    clientName: 'galaxy-dev-orchestration-m2m',
    secretName: 'galaxy/dev/orchestration/m2m-client-secret',
  },
  // add-appointment-flowback (task 8.1; design › Security and IAM › item 1):
  // one additive registry entry — the hub becomes an event PRODUCER for the
  // first time (the notification ingress publishes the two appointment event
  // types). Its client id joins the hub's GALAXY_AUTH_AUDIENCE automatically
  // (componentM2mClientIdList is derived from the whole registry — ADR-0004;
  // the m-1252 lesson is handled by that derivation, so the hub's publish
  // tokens pass the event-hub audience check with NO event-hub prop change)
  // and is CONSUMED by Galaxy-dev-IntegrationHub (GALAXY_M2M_CLIENT_ID + the
  // integrationHubPublishBinding interpolation — the Cedar permit pins
  // context.sourceComponent == "integration-hub", so the hub can publish
  // ONLY as its own source; TM-01).
  {
    component: 'integration-hub',
    clientName: 'galaxy-dev-integration-hub-m2m',
    secretName: 'galaxy/dev/integration-hub/m2m-client-secret',
  },
  // add-notification-service (task 8.2; design › Stack layout + Migration
  // Plan): one additive registry entry. Its client id joins the hub's
  // GALAXY_AUTH_AUDIENCE automatically (componentM2mClientIdList is derived
  // from the whole registry — ADR-0004; the m-1252 lesson is handled by that
  // derivation, so the hub's publish tokens pass the event-hub audience check
  // with NO event-hub prop change) and is CONSUMED by Galaxy-dev-Notifications
  // (GALAXY_M2M_CLIENT_ID + the notificationsPublishBinding /
  // notificationsRegisterHub / notificationsIdentityRead /
  // notificationsProjectRead interpolations — the client-id-pinned Cedar
  // policies live in the Notifications stack, board m-1143).
  {
    component: 'notifications',
    clientName: 'galaxy-dev-notifications-m2m',
    secretName: 'galaxy/dev/notifications/m2m-client-secret',
  },
];

/**
 * The simulator-identity registry (add-cpq-simulator task 6.1; ADR-0008
 * decision 4, extending ADR-0003/0004 to external-system simulators acting
 * as M2M *clients*). Deliberately **separate** from {@link
 * PUBLISHER_REGISTRY}: a simulator emits no hub events (HLD D10), so its
 * client id must NOT join the hub's `GALAXY_AUTH_AUDIENCE` — folding it in
 * would grant an unneeded publish privilege. The clients are provisioned by
 * the SAME `m2m-provisioner` asset + provider (get-or-create by client name;
 * the secret is written straight to Secrets Manager, only the client id is
 * returned — ADR-0004), and the provisioner's secret-path grant covers every
 * entry of both registries.
 *
 * Future simulators (change 8: cosmos, oso, nrm, inventories) add one entry
 * here; nothing else in this stack changes.
 */
const SIMULATOR_REGISTRY: readonly PublisherEntry[] = [
  // add-cpq-simulator (task 6.1; design › §6a): the CPQ simulator's dedicated
  // outbound M2M client. Consumed by Galaxy-dev-CpqSimulator
  // (GALAXY_CPQ_M2M_CLIENT_ID) and Galaxy-dev-OrderIntakeStub (the stub's
  // auth audience) — never by the hub.
  {
    component: 'cpq-simulator',
    clientName: 'galaxy-dev-cpq-simulator-m2m',
    secretName: 'galaxy/dev/cpq-simulator/m2m-client-secret',
  },
];

/**
 * The runtime-identity registry (add-agent-runtime-and-mcp-gateway task 1.4;
 * design › Runtime M2M identity placement, owner-approved amendment D5).
 * Deliberately **separate** from {@link PUBLISHER_REGISTRY} and {@link
 * SIMULATOR_REGISTRY}: the agent runtime's one read-only service identity
 * publishes nothing, so its client id must NOT join the hub's
 * `GALAXY_AUTH_AUDIENCE` (`componentM2mClientIdList` derives from
 * `PUBLISHER_REGISTRY` ONLY). The entry uses the same shape as the other
 * registries (`component`, `clientName`, `secretName`); the delivered
 * `m2m-provisioner` creates the client (get-or-create by client name) and
 * writes the returned client secret straight to Secrets Manager — only the
 * client id is returned to CloudFormation. The secret path is the only
 * reference to it anywhere in the repository (never a value).
 */
const RUNTIME_REGISTRY: readonly PublisherEntry[] = [
  {
    component: 'agent-runtime',
    clientName: 'galaxy-dev-agent-runtime-m2m',
    secretName: 'galaxy/dev/agent-runtime/m2m-client-secret',
  },
];

/**
 * Every registry entry (publishers + simulators + runtime identities) the
 * provisioner covers: its secret-path grant and the provisioning loop iterate
 * ALL_REGISTRY. ONLY `PUBLISHER_REGISTRY` entries join the hub audience
 * (see {@link ComponentIdentitiesStack.componentM2mClientIdList}).
 */
const ALL_REGISTRY: readonly PublisherEntry[] = [
  ...PUBLISHER_REGISTRY,
  ...SIMULATOR_REGISTRY,
  ...RUNTIME_REGISTRY,
];

export class ComponentIdentitiesStack extends cdk.Stack {
  /**
   * component → client id map (deploy-time tokens; CFN resolves them).
   * Consumed by the component stacks (each reads its own entry) and rendered
   * as the `PublisherClientIds` output.
   */
  public readonly clientIds: Record<string, string>;
  /**
   * The comma-joined client-id list, folded into the hub's
   * `GALAXY_AUTH_AUDIENCE` by EventHub (the m-0076 fix). Derived from
   * {@link PUBLISHER_REGISTRY} ONLY — simulator identities
   * ({@link SIMULATOR_REGISTRY}) publish nothing (HLD D10) and must never
   * join the hub audience.
   */
  public readonly componentM2mClientIdList: string;
  /** The product-catalog publisher client id (consumed by ProductCatalog). */
  public readonly productCatalogClientId: string;
  /** The service-catalog publisher client id (consumed by ServiceCatalog). */
  public readonly serviceCatalogClientId: string;
  /**
   * The product-ordering publisher client id (add-product-ordering task 7.1;
   * consumed by ProductOrdering — GALAXY_M2M_CLIENT_ID + the
   * productOrderingPublishBinding — and by ProductCatalog's
   * GALAXY_AUTH_AUDIENCE, D4/ADR-0009).
   */
  public readonly productOrderingClientId: string;
  /**
   * The service-ordering publisher client id (add-service-ordering task 7.1;
   * consumed by ServiceOrdering — GALAXY_M2M_CLIENT_ID + the three Cedar
   * policy interpolations — and by ProductOrdering's and ServiceCatalog's
   * GALAXY_AUTH_AUDIENCE, D3/D4/ADR-0015).
   */
  public readonly serviceOrderingClientId: string;
  /**
   * The party-account publisher client id (add-party-account task 8.1; D9 —
   * consumed by PartyAccount: GALAXY_M2M_CLIENT_ID + the
   * partyAccountPublishBinding interpolation).
   */
  public readonly partyAccountClientId: string;
  /**
   * The CPQ simulator's outbound M2M client id (consumed by CpqSimulator and
   * OrderIntakeStub; ADR-0008 decision 4). NOT part of the hub audience.
   */
  public readonly cpqSimulatorClientId: string;
  /**
   * The inventory-sync publisher client id (add-inventory-sync task 8.1;
   * consumed by InventorySync — GALAXY_M2M_CLIENT_ID + the
   * inventorySyncPublishBinding interpolation + the submitInventoryUpdate
   * cedar pin). Part of the hub audience (PUBLISHER_REGISTRY entry).
   */
  public readonly inventorySyncClientId: string;
  /**
   * The project-management publisher client id (add-project-management-core
   * task 7.1; design › Migration Plan 3 — consumed by ProjectManagement:
   * GALAXY_M2M_CLIENT_ID + the projectManagementPublishBinding
   * interpolation + the projectManagementRegisterHub grant). Part of the hub
   * audience (PUBLISHER_REGISTRY entry).
   */
  public readonly projectManagementClientId: string;
  /**
   * The billing-bridge publisher client id (add-nrm-simulator-and-billing-bridge
   * task 8.1; design › §10/D4 — consumed by BillingBridge: GALAXY_M2M_CLIENT_ID
   * + the billingBridgePublishBinding interpolation + the billingViewRegistry
   * grant + the submitter audience entry). Part of the hub audience
   * (PUBLISHER_REGISTRY entry).
   */
  public readonly billingBridgeClientId: string;
  /**
   * The model-registry publisher client id (add-model-registry task 6.1;
   * design › Migration Plan step 2 — consumed by ModelRegistry:
   * GALAXY_M2M_CLIENT_ID + the modelRegistryPublishBinding interpolation).
   * Part of the hub audience (PUBLISHER_REGISTRY entry).
   */
  public readonly modelRegistryClientId: string;
  /**
   * The orchestration publisher client id (add-orchestration task 7.1;
   * design › Migration Plan 3 — consumed by Orchestration: GALAXY_M2M_CLIENT_ID
   * + the orchestrationRegisterHub / orchestrationPublishBinding interpolations
   * + the two named-Client report grants (TM-ORCH-05), and by IntegrationHub:
   * the seam audience gate + the hub_caller durable-mode seed row). Part of the
   * hub audience (PUBLISHER_REGISTRY entry).
   */
  public readonly orchestrationClientId: string;
  /**
   * The integration-hub publisher client id (add-appointment-flowback task
   * 8.1; design › Security and IAM › item 1 — consumed by IntegrationHub:
   * GALAXY_M2M_CLIENT_ID + the integrationHubPublishBinding interpolation;
   * the hub becomes an event producer for the first time). Part of the hub
   * audience (PUBLISHER_REGISTRY entry — the client id joins the event-hub's
   * GALAXY_AUTH_AUDIENCE via the whole-registry derivation, no event-hub prop
   * change).
   */
  public readonly integrationHubClientId: string;
  /**
   * The notifications publisher client id (add-notification-service task
   * 8.2; design › Stack layout + Migration Plan — consumed by Notifications:
   * GALAXY_M2M_CLIENT_ID + the notificationsPublishBinding /
   * notificationsRegisterHub / notificationsIdentityRead /
   * notificationsProjectRead interpolations). Part of the hub audience
   * (PUBLISHER_REGISTRY entry — the client id joins the event-hub's
   * GALAXY_AUTH_AUDIENCE via the whole-registry derivation, no event-hub prop
   * change).
   */
  public readonly notificationsClientId: string;
  /**
   * The agent-runtime runtime M2M client id (add-agent-runtime-and-mcp-gateway
   * task 1.4; design › Runtime M2M identity placement — the non-publishing
   * RUNTIME_REGISTRY entry). Consumed by Galaxy-dev-ModelRegistry's additive
   * GALAXY_AUTH_AUDIENCE and by Galaxy-dev-AgentRuntime (GALAXY_M2M_CLIENT_ID /
   * the gateway allowedClients). NOT part of the hub audience: the runtime
   * identity publishes nothing and `componentM2mClientIdList` derives from
   * PUBLISHER_REGISTRY only.
   */
  public readonly agentRuntimeClientId: string;

  constructor(scope: Construct, id: string, props: ComponentIdentitiesStackProps) {
    super(scope, id, props);

    // One stack = one component group; the aspect checks this stack-level tag.
    Tags.of(this).add('component', 'component-identities');

    const region = this.region;
    const account = this.account;

    // ------------------------------------------------- M2M provisioner (CR)
    // ONE provisioner function + provider for the whole registry (the
    // delivered m2m-provisioner asset, get-or-create by client name). Each
    // registry entry gets its own CustomResource; the function's IAM covers
    // every registry secret path. The secret is written straight to Secrets
    // Manager and only the client id is returned to CloudFormation (TM-06/T-9).
    const provisionerFunction = new GalaxyPythonFunction(this, 'M2MProvisionerFunction', {
      component: 'component-identities',
      entry: path.join(__dirname, '..', 'lambda', 'm2m-provisioner'),
      handler: 'galaxy_m2m_provisioner.handler.lambda_handler',
      description:
        'Galaxy component M2M publisher-identity provisioning custom resource (ADR-0004)',
      timeout: Duration.minutes(2),
      policyStatements: [
        new iam.PolicyStatement({
          actions: [
            'cognito-idp:CreateUserPoolClient',
            'cognito-idp:DescribeUserPoolClient',
            'cognito-idp:ListUserPoolClients',
          ],
          resources: [props.userPoolArn],
        }),
        new iam.PolicyStatement({
          actions: [
            'secretsmanager:CreateSecret',
            'secretsmanager:PutSecretValue',
            'secretsmanager:DescribeSecret',
          ],
          // Scoped to every registry's secret paths (ALL_REGISTRY: publishers,
          // simulators AND the non-publishing agent-runtime runtime identity —
          // the wildcard is confined to each entry's path; Secrets Manager
          // ARNs carry a random suffix).
          resources: ALL_REGISTRY.map(
            (entry) =>
              `arn:aws:secretsmanager:${region}:${account}:secret:${entry.secretName}*`,
          ),
        }),
      ],
    });
    const provisionerProvider = new cr.Provider(this, 'M2MProvider', {
      onEventHandler: provisionerFunction,
    });

    // ------------------------------------------------- registry entries (CRs)
    // ONE CustomResource per entry across BOTH registries (publishers and
    // simulators), all sharing the single provisioner function + provider.
    this.clientIds = {};
    for (const entry of ALL_REGISTRY) {
      const clientResource = new cdk.CustomResource(
        this,
        `M2MClient-${entry.component}`,
        {
          serviceToken: provisionerProvider.serviceToken,
          resourceType: 'Custom::GalaxyComponentM2MClient',
          properties: {
            UserPoolId: props.userPoolId,
            ClientName: entry.clientName,
            SecretName: entry.secretName,
          },
        },
      );
      this.clientIds[entry.component] = clientResource.getAttString('ClientId');
    }

    this.productCatalogClientId = this.clientIds['product-catalog'];
    this.serviceCatalogClientId = this.clientIds['service-catalog'];
    this.productOrderingClientId = this.clientIds['product-ordering'];
    this.serviceOrderingClientId = this.clientIds['service-ordering'];
    this.partyAccountClientId = this.clientIds['party-account'];
    this.cpqSimulatorClientId = this.clientIds['cpq-simulator'];
    this.inventorySyncClientId = this.clientIds['inventory-sync'];
    this.projectManagementClientId = this.clientIds['project-management'];
    this.billingBridgeClientId = this.clientIds['billing-bridge'];
    this.modelRegistryClientId = this.clientIds['model-registry'];
    this.orchestrationClientId = this.clientIds['orchestration'];
    this.integrationHubClientId = this.clientIds['integration-hub'];
    this.notificationsClientId = this.clientIds['notifications'];
    // The runtime M2M client (task 1.4; RUNTIME_REGISTRY) — a read-only service
    // identity with no publish privilege.
    this.agentRuntimeClientId = this.clientIds['agent-runtime'];
    // The hub audience list is derived from PUBLISHER_REGISTRY ONLY: the
    // simulator's client id is deliberately excluded (it publishes nothing,
    // HLD D10 — adding it would grant an unneeded publish privilege) and so is
    // the agent runtime's runtime M2M client id (RUNTIME_REGISTRY, task 1.4 —
    // it publishes nothing; adding it would grant an unneeded publish right).
    this.componentM2mClientIdList = Fn.join(
      ',',
      PUBLISHER_REGISTRY.map((entry) => this.clientIds[entry.component]),
    );

    // ---------------------------------------------------------------- outputs
    // The component→client-id map (rendered as a JSON string — each client id
    // is a deploy-time token, so the map is assembled by interpolating the
    // tokens into the JSON structure; CFN resolves it at deploy) and the
    // comma-joined list (EventHub's audience). The component stacks consume
    // their own entry from `clientIds` directly.
    const publisherClientIdsJson = `{${PUBLISHER_REGISTRY.map(
      (entry) => `"${entry.component}":"${this.clientIds[entry.component]}"`,
    ).join(',')}}`;
    new CfnOutput(this, 'PublisherClientIds', {
      value: publisherClientIdsJson,
      description: 'component → M2M publisher client id map (ADR-0004 registry)',
    });
    new CfnOutput(this, 'ComponentM2mClientIdList', {
      value: this.componentM2mClientIdList,
      description: 'Comma-joined component M2M client ids (EventHub GALAXY_AUTH_AUDIENCE)',
    });
    // The simulator→client-id map (add-cpq-simulator task 6.1; ADR-0008
    // decision 4). Rendered like PublisherClientIds (deploy-time tokens
    // interpolated into the JSON structure). Consumed by the simulator and
    // stub stacks; NOT folded into the hub audience.
    const simulatorClientIdsJson = `{${SIMULATOR_REGISTRY.map(
      (entry) => `"${entry.component}":"${this.clientIds[entry.component]}"`,
    ).join(',')}}`;
    new CfnOutput(this, 'SimulatorClientIds', {
      value: simulatorClientIdsJson,
      description: 'component → simulator M2M client id map (ADR-0008 decision 4 registry)',
    });
    // The agent-runtime runtime M2M client id (add-agent-runtime-and-mcp-gateway
    // task 1.4; design › Runtime M2M identity placement). Consumed by
    // Galaxy-dev-ModelRegistry's additive GALAXY_AUTH_AUDIENCE and by
    // Galaxy-dev-AgentRuntime; NOT folded into the hub audience
    // (componentM2mClientIdList derives from PUBLISHER_REGISTRY only).
    new CfnOutput(this, 'AgentRuntimeClientId', {
      value: this.agentRuntimeClientId,
      description:
        'agent-runtime runtime M2M client id (non-publishing RUNTIME_REGISTRY identity)',
    });

    // ---------------------------------------------------------- acknowledgments
    // Documented cdk-nag suppressions (written reasons), matching the identity
    // stack's provisioner acknowledgments.

    // L1 — Galaxy standardizes on Python 3.13 (AGENTS.md §5); AwsSolutions-L1
    // compares against the latest runtime known to aws-cdk-lib 2.278
    // (python3.15), which Galaxy does not target.
    const l1Reason =
      'Galaxy standardizes on Python 3.13 (AGENTS.md section 5); AwsSolutions-L1 compares ' +
      'against the latest runtime known to aws-cdk-lib 2.278 (python3.15), which Galaxy ' +
      'does not target.';
    // IAM4 — the execution role carries the standard AWS-managed CloudWatch Logs
    // policy (AWSLambdaBasicExecutionRole) plus scoped least-privilege inline
    // statements (ADR-0004).
    const iam4Reason =
      'The Lambda execution role uses the AWS-managed AWSLambdaBasicExecutionRole policy ' +
      '(CloudWatch Logs write only), the standard minimal Lambda role, plus scoped ' +
      'least-privilege inline statements (ADR-0004).';
    // IAM5 — the secret-path grants use a trailing wildcard (Secrets Manager
    // ARNs carry a random suffix), confined to the registry's secret paths.
    const iam5Reason =
      'Secrets Manager appends a random suffix to secret ARNs, so the secret-path grants ' +
      'use a trailing wildcard; the wildcard is confined to the ADR-0004 registry secret ' +
      'paths (galaxy/dev/<component>/m2m-client-secret), including the non-publishing ' +
      'agent-runtime runtime identity entry (galaxy/dev/agent-runtime/m2m-client-secret).';

    Validations.of(provisionerFunction).acknowledge({ id: 'AwsSolutions-L1', reason: l1Reason });
    if (provisionerFunction.role) {
      Validations.of(provisionerFunction.role).acknowledge({ id: 'AwsSolutions-IAM4', reason: iam4Reason });
      Validations.of(provisionerFunction.role).acknowledge({ id: 'AwsSolutions-IAM5', reason: iam5Reason });
    }

    // The CDK custom-resources Provider framework Lambda + ServiceRole are
    // aws-cdk-lib internals Galaxy does not control.
    const frameworkReason =
      'CDK custom-resources Provider framework internal (aws-cdk-lib): the framework ' +
      'Lambda runtime, its AWS-managed ServiceRole policy, and its invoke/CloudFormation-' +
      'response policy are set by aws-cdk-lib, not by Galaxy.';
    Validations.of(provisionerProvider).acknowledge({ id: 'AwsSolutions-L1', reason: frameworkReason });
    Validations.of(provisionerProvider).acknowledge({ id: 'AwsSolutions-IAM4', reason: frameworkReason });
    Validations.of(provisionerProvider).acknowledge({ id: 'AwsSolutions-IAM5', reason: frameworkReason });
  }
}