#!/usr/bin/env node
import * as cdk from 'aws-cdk-lib';
import { AwsSolutionsChecks } from 'cdk-nag';
import { AgentRuntimeStack } from '../lib/agent-runtime-stack';
import { RegionConfinementCheck, RequiredTagsCheck } from '../lib/aspects';
import { BaselineStack } from '../lib/baseline-stack';
import { BillingBridgeStack } from '../lib/billing-bridge-stack';
import { ComponentIdentitiesStack } from '../lib/component-identities-stack';
import { CpqSimulatorStack } from '../lib/cpq-simulator-stack';
import { EmailCaptureSimulatorStack } from '../lib/email-capture-simulator-stack';
import { EventHubStack } from '../lib/event-hub-stack';
import { FoundationStack } from '../lib/foundation-stack';
import { FulfillmentSimulatorStack } from '../lib/fulfillment-simulator-stack';
import { HubSeedStack } from '../lib/hub-seed-stack';
import { IdentityStack, USER_POOL_DOMAIN } from '../lib/identity-stack';
import { IdentityAccessStack } from '../lib/identity-access-stack';
import { IntegrationHubStack } from '../lib/integration-hub-stack';
import { IntegrationHubStubStack } from '../lib/integration-hub-stub-stack';
import { InventorySimulatorStack } from '../lib/inventory-simulator-stack';
import { InventorySyncStack } from '../lib/inventory-sync-stack';
import { ModelRegistryStack } from '../lib/model-registry-stack';
import { NotificationsStack } from '../lib/notifications-stack';
import { NrmSimulatorStack } from '../lib/nrm-simulator-stack';
import { OrchestrationStack } from '../lib/orchestration-stack';
import { OrderIntakeStubStack } from '../lib/order-intake-stub-stack';
import { PartyAccountStack } from '../lib/party-account-stack';
import { PartySimulatorStack } from '../lib/party-simulator-stack';
import { PortalEventsStack } from '../lib/portal-events-stack';
import { DOCUMENTS_BUCKET, ProjectManagementStack } from '../lib/project-management-stack';
import { WebHostingStack, builtApp } from '../lib/web-hosting-stack';
import { ProductCatalogStack } from '../lib/product-catalog-stack';
import { ProductOrderingStack } from '../lib/product-ordering-stack';
import { ServiceCatalogStack } from '../lib/service-catalog-stack';
import { ServiceOrderingStack } from '../lib/service-ordering-stack';

/**
 * Galaxy CDK app entry point (task 3.4 of add-platform-baseline).
 *
 * Wires, in order:
 *  1. app-level tags (`project`, `env`) applied to every stack and resource;
 *  2. the two synth-time guard aspects (region confinement, required tags);
 *  3. cdk-nag v3 `AwsSolutionsChecks` as a policy-validation plugin;
 *  4. the baseline stack, pinned to us-east-2 (AGENTS.md §7);
 *  5. the single acknowledged `AwsSolutions-APIG4` suppression on the health
 *     API construct (design.md §Nag).
 *
 * Later changes add sibling stacks here, each with the same pinned env.
 */
const app = new cdk.App();

// 1. App-level tags. `Tags.of(app)` propagates to every stack and resource.
cdk.Tags.of(app).add('project', 'galaxy');
cdk.Tags.of(app).add('env', 'dev');

// 2. Synth-time guards. RequiredTagsCheck must run at READONLY priority so it
// observes the final tag state after the mutating Tag aspects (see aspects.ts).
cdk.Aspects.of(app).add(new RegionConfinementCheck('us-east-2'));
cdk.Aspects.of(app).add(new RequiredTagsCheck(['project', 'env', 'component']), {
  priority: cdk.AspectPriority.READONLY,
});

// 3. cdk-nag v3: register the AwsSolutions pack as a policy-validation plugin.
// Nag errors fail `cdk synth`, so no resources are created when the scan fails.
cdk.Validations.of(app).addPlugins(new AwsSolutionsChecks(app));

// 4. The baseline stack, pinned to us-east-2. The account resolves from the
// CLI profile at deploy time (CDK_DEFAULT_ACCOUNT is unset during synth).
const baseline = new BaselineStack(app, 'Galaxy-dev-Baseline', {
  env: { account: process.env.CDK_DEFAULT_ACCOUNT, region: 'us-east-2' },
});

// 4b. The platform's first shared data infrastructure (add-identity-access
// Decision 7): the DSQL cluster + shared idempotency table. Deploy order is
// Foundation → Identity (the Identity stack consumes the Foundation outputs).
const foundation = new FoundationStack(app, 'Galaxy-dev-Foundation', {
  env: { account: process.env.CDK_DEFAULT_ACCOUNT, region: 'us-east-2' },
});

// 4c. The identity stack (add-identity-access): Cognito, Verified Permissions,
// the identity HTTP API (authorizer seam unset — handler-side auth), and the
// M2M-provisioning + seed custom resources. Its cdk-nag acknowledgments live on
// the constructs inside the stack, so no handle is kept here — except the
// cross-stack outputs the event-hub stack consumes (policy store, user pool,
// M2M client), which are read off the stack instance below.
const identity = new IdentityStack(app, 'Galaxy-dev-Identity', {
  env: { account: process.env.CDK_DEFAULT_ACCOUNT, region: 'us-east-2' },
  dsqlClusterEndpoint: foundation.cluster.attrEndpoint,
  dsqlClusterArn: foundation.cluster.attrResourceArn,
  idempotencyTableName: foundation.idempotencyTable.tableName,
});

// 4c-bis. The component-identities stack (ADR-0004, deploy-fix for board
// m-0076): the publisher-identity registry. Deployed AFTER Identity and BEFORE
// EventHub; depends only on Identity (user pool id/arn). It provisions each
// component publisher's dedicated M2M client (reusing the delivered
// m2m-provisioner asset, get-or-create by client name) and exposes the
// component→client-id map. EventHub folds the ids into its audience;
// ProductCatalog consumes its own. Deploy order: Foundation → Identity →
// ComponentIdentities → EventHub → ProductCatalog (acyclic).
const componentIdentities = new ComponentIdentitiesStack(app, 'Galaxy-dev-ComponentIdentities', {
  env: { account: process.env.CDK_DEFAULT_ACCOUNT, region: 'us-east-2' },
  userPoolId: identity.userPoolId,
  userPoolArn: identity.userPoolArn,
});

// 4c-tris. The identity-access stack (add-notification-service task 8.4;
// design › Stack layout › Audience wiring — board m-2029): the identity-access
// HTTP API, split OUT of Galaxy-dev-Identity into its own stack that deploys
// AFTER ComponentIdentities. This is what makes the notificationsM2mClientId
// audience entry cycle-free: Identity deploys BEFORE ComponentIdentities
// (ComponentIdentities consumes Identity's user pool), so a client-id token
// reference from Identity would close a CFN cycle (the m-1143 lesson); here
// the reference is one-way (IdentityAccess → Identity + ComponentIdentities).
// The user pool, Cedar store, M2M provisioning, migrations and seeds stay in
// Identity. NOTE the endpoint change: the identity-access API URL changes
// (new stack → new API `galaxy-dev-identity-access`); the only programmatic
// consumer is Galaxy-dev-Notifications (not yet deployed — nothing live
// breaks; the runbook/demo/e2e references update with it — board m-2042).
// Deploy order: Foundation → Identity → ComponentIdentities →
// **IdentityAccess** → EventHub → … → Notifications.
const identityAccess = new IdentityAccessStack(app, 'Galaxy-dev-IdentityAccess', {
  env: { account: process.env.CDK_DEFAULT_ACCOUNT, region: 'us-east-2' },
  dsqlClusterEndpoint: foundation.cluster.attrEndpoint,
  dsqlClusterArn: foundation.cluster.attrResourceArn,
  idempotencyTableName: foundation.idempotencyTable.tableName,
  policyStoreId: identity.policyStoreId,
  policyStoreArn: identity.policyStoreArn,
  userPoolId: identity.userPoolId,
  userPoolArn: identity.userPoolArn,
  webClientClientId: identity.webClientClientId,
  m2mClientId: identity.m2mClientId,
  // The entry the m-2029 cycle blocked from Identity (ADR-0004 registry
  // convention preserved — the client stays a ComponentIdentities
  // PUBLISHER_REGISTRY entry, never moved into Identity).
  notificationsM2mClientId: componentIdentities.notificationsClientId,
});

// 4d. The event-hub stack (add-event-hub): the EventBridge custom bus that is
// the TMF688 hub, the dedupe/fault tables, the hub HTTP API (authorizer seam
// unset — handler-side auth; explicit stage throttle), the outbox sweeper, the
// additive Cedar policies in the EXISTING policy store, the eventOperator role
// seed + group, and the demo consumer's pre-provisioned queue + DLQ + ESM.
// Deploy order: Foundation → Identity → ComponentIdentities → EventHub.
const eventHub = new EventHubStack(app, 'Galaxy-dev-EventHub', {
  env: { account: process.env.CDK_DEFAULT_ACCOUNT, region: 'us-east-2' },
  dsqlClusterEndpoint: foundation.cluster.attrEndpoint,
  dsqlClusterArn: foundation.cluster.attrResourceArn,
  idempotencyTableName: foundation.idempotencyTable.tableName,
  policyStoreId: identity.policyStoreId,
  policyStoreArn: identity.policyStoreArn,
  userPoolId: identity.userPoolId,
  userPoolArn: identity.userPoolArn,
  webClientClientId: identity.webClientClientId,
  m2mClientId: identity.m2mClientId,
  // ADR-0004 (the m-0076 fix): the component M2M publisher client ids are
  // folded into the hub's GALAXY_AUTH_AUDIENCE so each component publisher's
  // dedicated token passes audience validation before the Cedar binding.
  // add-appointment-flowback task 8.1: the integration-hub publisher client id
  // joins the list automatically (componentM2mClientIdList is derived from the
  // whole PUBLISHER_REGISTRY — no event-hub prop change; the m-1252 lesson).
  componentM2mClientIds: componentIdentities.componentM2mClientIdList,
});

// 4c-ter. The integration-hub stack (add-integration-hub task 7.2; design ›
// §8): the system registry + generic connector hub — HTTP API (authorizer seam
// unset — handler-side auth) with F-07 per-route throttling, the router
// Lambda, the health + delivery sweepers (two 1-minute Scheduler rules), the
// DSQL migration custom resource, the DynamoDB correlation + rate-limit
// tables and the OpenAPI S3 bucket. The `hub_caller` seed lives in the
// standalone HubSeed stack (board m-0744 → m-0745 arbitration: the seed
// references InventorySync outputs while task 10.3's seam flip references
// this stack's API output from InventorySync — keeping the seed here would
// form a CFN stack cycle).
//
// CONSTRUCTION MOVED HERE (add-intake-routing-and-agreement; board m-1333):
// Galaxy-dev-ProductOrdering consumes this stack's `apiEndpoint` as
// `GALAXY_HUB_URL` (the agreement client's hub `/invoke` seam — design ›
// Configuration) and seeds the product-ordering `hub_caller` row (the
// billing-bridge pattern; the table is created by this stack's migrations CR,
// so ProductOrdering carries a stack-level dependency on this stack). The
// edge is ONE-WAY (ProductOrdering → IntegrationHub): this stack's audience
// gate references ComponentIdentities client-id tokens, never ProductOrdering,
// so it cannot close a CFN cycle. Construction order in this file does not
// change the deploy order (CloudFormation orders stacks by dependencies).
//
// CONSTRUCTION AFTER EventHub (add-appointment-flowback task 8.1): the stack
// now consumes EventHub's API endpoint as `hubPublishUrl` (the router's
// GALAXY_HUB_PUBLISH_URL — the hub becomes an event producer for the first
// time, ADR-0001). The edge is ONE-WAY (IntegrationHub → EventHub): EventHub
// references no IntegrationHub output, so it cannot close a CFN cycle.
//
// The `Galaxy-dev-IntegrationHubStub` stack (task 7.3; design D15) is wired
// below once the hub stack exists: it consumes this stack's API endpoint as
// `hubApiEndpoint` (the stub signs its callbacks to the hub receiver), so the
// deploy order is IntegrationHub → IntegrationHubStub.
const integrationHub = new IntegrationHubStack(app, 'Galaxy-dev-IntegrationHub', {
  env: { account: process.env.CDK_DEFAULT_ACCOUNT, region: 'us-east-2' },
  dsqlClusterEndpoint: foundation.cluster.attrEndpoint,
  dsqlClusterArn: foundation.cluster.attrResourceArn,
  idempotencyTableName: foundation.idempotencyTable.tableName,
  policyStoreId: identity.policyStoreId,
  policyStoreArn: identity.policyStoreArn,
  userPoolId: identity.userPoolId,
  webClientClientId: identity.webClientClientId,
  // The seam's M2M audience gate (design › D11): the CALLER components' M2M
  // client ids, comma-joined. The first caller is inventory-sync, whose
  // dedicated client is registered by change/add-inventory-sync in
  // ComponentIdentities (merged — D16 coordination point resolved);
  // billing-bridge onboarded as the second caller (change/add-nrm-simulator-
  // and-billing-bridge; board m-0857 / BB-DEV-1: without its client id here
  // the bridge's registry read is rejected 401 InvalidAudience);
  // add-intake-routing-and-agreement task 7.2: product-ordering onboarded as
  // the THIRD caller (the agreement read's hub `/invoke` seam — without its
  // client id here the seam rejects product-ordering's bearer 401
  // InvalidAudience; the matching `hub_caller` row is seeded by the
  // ProductOrdering stack, board m-1333);
  // orchestration onboarded as the FOURTH caller (add-orchestration task 7.1;
  // its plan-item durable executions call /invoke + /poll with their own M2M
  // token — without its client id here the hub seam 401s every durable wait).
  // Add further caller ids as they onboard.
  hubAudienceClientIds: `${componentIdentities.inventorySyncClientId},${componentIdentities.billingBridgeClientId},${componentIdentities.productOrderingClientId},${componentIdentities.orchestrationClientId}`,
  // add-orchestration task 7.1 (design › Migration Plan 5): the orchestration
  // hub_caller durable-mode seed row + the TM-ORCH-03 ARN-only
  // SendDurableExecutionCallback* grant on the hub router role (deterministic
  // plan-item function ARN — board m-1143/m-0751: never a cross-stack token
  // reference, which would close a CFN cycle).
  orchestrationM2mClientId: componentIdentities.orchestrationClientId,
  // add-appointment-flowback task 8.1 (design › Security and IAM): the hub's
  // dedicated publisher M2M client id (ComponentIdentities PUBLISHER_REGISTRY)
  // — the `integrationHubPublishBinding` Cedar interpolation + the router's
  // GALAXY_M2M_CLIENT_ID. Its client id joins the event-hub audience via the
  // whole-registry derivation (no event-hub prop change).
  integrationHubPublisherClientId: componentIdentities.integrationHubClientId,
  // ADR-0001: the hub publish boundary is the only write path to the bus —
  // the router's GALAXY_HUB_PUBLISH_URL (the HubPublisher's target; the
  // delivered derivation from the EventHub API endpoint).
  hubPublishUrl: `${eventHub.apiEndpoint}/tmf-api/event/v4/publish`,
  // The Cognito OAuth2 token endpoint lives on the user-pool **domain** host
  // (the delivered derivation — same shape as the product-ordering stack).
  authTokenEndpoint: `https://${USER_POOL_DOMAIN}.auth.us-east-2.amazoncognito.com/oauth2/token`,
  // No receiverSecretArns prop (board m-0749 RR-01 → m-0751): the hub's
  // receiver-secret grants are deterministic ARN strings built inside the
  // stack (galaxy/dev/inventory-sync/callback-hmac-*), NOT cross-stack
  // references to the InventorySync secret export — so task 10.3's seam flip
  // (InventorySync GALAXY_HUB_URL from this stack's apiUrl output) cannot
  // close the two stacks into a CFN cycle.
});

// 4e. The product-catalog stack (add-product-catalog): the TMF620 product
// specification API + router Lambda, the DSQL-migration + seed custom
// resources, the catalogManager role seed + group, and its two additive Cedar
// policies in the EXISTING policy store. ADR-0004 (deploy-fix): the dedicated
// M2M publisher client is CONSUMED from ComponentIdentities (not provisioned
// here), which breaks the EventHub↔ProductCatalog audience cycle. Deploy order:
// Foundation → Identity → ComponentIdentities → EventHub → ProductCatalog.
const productCatalog = new ProductCatalogStack(app, 'Galaxy-dev-ProductCatalog', {
  env: { account: process.env.CDK_DEFAULT_ACCOUNT, region: 'us-east-2' },
  dsqlClusterEndpoint: foundation.cluster.attrEndpoint,
  dsqlClusterArn: foundation.cluster.attrResourceArn,
  idempotencyTableName: foundation.idempotencyTable.tableName,
  policyStoreId: identity.policyStoreId,
  policyStoreArn: identity.policyStoreArn,
  userPoolId: identity.userPoolId,
  webClientClientId: identity.webClientClientId,
  // ADR-0001: the hub publish boundary is the only write path to the bus.
  hubPublishUrl: `${eventHub.apiEndpoint}/tmf-api/event/v4/publish`,
  // ADR-0004: the dedicated product-catalog M2M publisher client id, consumed
  // from the ComponentIdentities registry (GALAXY_M2M_CLIENT_ID + the
  // productCatalogPublishBinding interpolation).
  m2mClientId: componentIdentities.productCatalogClientId,
  // add-product-ordering task 7.1 (D4/ADR-0009): the product-ordering M2M
  // client id joins the catalog's GALAXY_AUTH_AUDIENCE — product-ordering
  // reads the catalog with its OWN dedicated M2M token (forward-caller-token,
  // ADR-0005), so its client id must pass audience validation. Additive.
  productOrderingM2mClientId: componentIdentities.productOrderingClientId,
  // BB-DEV-2 (board m-0865): the billing-bridge M2M client id joins the
  // catalog's GALAXY_AUTH_AUDIENCE — billing-bridge's billability read (D12)
  // is a direct M2M GET to product-catalog (auth-only, no Cedar), so its
  // client id must pass audience validation or the read 401s and every
  // charge-start leg 503s. Additive.
  billingBridgeM2mClientId: componentIdentities.billingBridgeClientId,
});

// 4f. The service-catalog stack (add-service-catalog): the TMF633 service
// specification / decomposition rule / fulfillment-pattern API + router Lambda,
// migration + seed custom resources, the serviceDesigner group + role seed and
// its two additive Cedar policies. The M2M publisher client is CONSUMED from
// ComponentIdentities (ADR-0004); the product-catalog API endpoint feeds
// GALAXY_PRODUCT_CATALOG_URL. Deploy order: ... → ProductCatalog → ServiceCatalog.
const serviceCatalog = new ServiceCatalogStack(app, 'Galaxy-dev-ServiceCatalog', {
  env: { account: process.env.CDK_DEFAULT_ACCOUNT, region: 'us-east-2' },
  dsqlClusterEndpoint: foundation.cluster.attrEndpoint,
  dsqlClusterArn: foundation.cluster.attrResourceArn,
  idempotencyTableName: foundation.idempotencyTable.tableName,
  policyStoreId: identity.policyStoreId,
  policyStoreArn: identity.policyStoreArn,
  userPoolId: identity.userPoolId,
  webClientClientId: identity.webClientClientId,
  hubPublishUrl: `${eventHub.apiEndpoint}/tmf-api/event/v4/publish`,
  m2mClientId: componentIdentities.serviceCatalogClientId,
  // add-orchestration: orchestration reads published patterns / service specs at plan-build time.
  orchestrationM2mClientId: componentIdentities.orchestrationClientId,
  productCatalogApiEndpoint: productCatalog.apiEndpoint,
  // add-service-ordering task 7.1 (D4/ADR-0015): the service-ordering M2M
  // client id joins the catalog's GALAXY_AUTH_AUDIENCE — service-ordering
  // reads/evaluates the catalog with its OWN dedicated M2M token
  // (forward-caller-token), so its client id must pass audience validation.
  // Additive.
  serviceOrderingM2mClientId: componentIdentities.serviceOrderingClientId,
});

// 4g. The CPQ simulator stack (add-cpq-simulator task 6.2; ADR-0008): the
// simulator deployed as a standalone external-system unit with its own HTTP API
// + router Lambda, the `/_sim/cpq` control API (authorizer seam unset —
// handler-side auth, D7), the `cpq-simulator-state` run-state table and the
// seed custom resource. The dedicated outbound M2M client is CONSUMED from the
// ComponentIdentities SIMULATOR_REGISTRY (ADR-0008 decision 4) — the simulator
// publishes no hub events (HLD D10), so its client id is NOT in the hub
// audience. Deploy order: ... → ComponentIdentities → CpqSimulator.
const cpqSimulator = new CpqSimulatorStack(app, 'Galaxy-dev-CpqSimulator', {
  env: { account: process.env.CDK_DEFAULT_ACCOUNT, region: 'us-east-2' },
  userPoolId: identity.userPoolId,
  webClientClientId: identity.webClientClientId,
  // The Cognito OAuth2 token endpoint lives on the user-pool **domain** host
  // (`<domain>.auth.<region>.amazoncognito.com`), NOT on `amazonaws.com` — the
  // latter does not resolve (NXDOMAIN), so the simulator's M2M token exchange
  // would fail. Same host shape as the product-catalog / service-catalog /
  // event-hub stacks.
  authTokenEndpoint: `https://${USER_POOL_DOMAIN}.auth.us-east-2.amazoncognito.com/oauth2/token`,
  cpqSimulatorClientId: componentIdentities.cpqSimulatorClientId,
  // The shared idempotency table the delivered IdempotencyGateway persists the
  // control command's Idempotency-Key to (design › Two-layer idempotency;
  // threat model T-11 — the gateway is reused, as in every component stack).
  idempotencyTableName: foundation.idempotencyTable.tableName,
});

// 4h. The order-intake stub stack (add-cpq-simulator task 6.3; HLD D6,
// ADR-0008 decision 3): a test-scoped stand-in for the product-ordering intake
// edge (retired when change 4 lands). The stub's auth audience is the CPQ
// simulator's client id (T-10); the cross-stack grant imports the simulator's
// API-function role and grants it sqs:SendMessage on the stub queue ONLY (T-5).
// Deploy order: ... → CpqSimulator → OrderIntakeStub.
new OrderIntakeStubStack(app, 'Galaxy-dev-OrderIntakeStub', {
  env: { account: process.env.CDK_DEFAULT_ACCOUNT, region: 'us-east-2' },
  userPoolId: identity.userPoolId,
  cpqSimulatorClientId: componentIdentities.cpqSimulatorClientId,
  cpqSimulatorApiFunctionRoleArn: cpqSimulator.apiFunctionRoleArn,
});

// 4j-pre. The inventory-sync stack (add-inventory-sync task 8.2; design › §10):
// the TMF637/638/639 inventory-update edge — HTTP API + router Lambda, SQS
// intake queue + DLQ + consumer Lambda + reconciliation-sweeper Lambda
// (Scheduler rate(1 minute), ADR-0015 plain Lambda), the DSQL-migration +
// assignment-seed custom resource and its three additive Cedar policies. The
// dedicated M2M publisher client is CONSUMED from ComponentIdentities
// (ADR-0004); the submitter client id is the same ComponentIdentities
// `inventory-sync` entry (board m-0329). Independent of InventorySimulator.
// The standalone HubSeed stack's `hub_caller` seed consumes this stack's API
// endpoint (the caller callback URL) + receiver-secret ARN as cross-stack
// references (add-integration-hub D16; design › §8.1/§8.2) — CFN orders
// InventorySync → HubSeed accordingly. IntegrationHub no longer references
// this stack at all (board m-0749 RR-01 → m-0751: its receiver-secret grants
// are deterministic ARNs), so task 10.3's seam flip (InventorySync
// GALAXY_HUB_URL from IntegrationHub's apiUrl output) stays one-way.
// Deploy order: Foundation → Identity → ComponentIdentities → EventHub → … →
// IntegrationHub → InventorySync → HubSeed.
const inventorySync = new InventorySyncStack(app, 'Galaxy-dev-InventorySync', {
  env: { account: process.env.CDK_DEFAULT_ACCOUNT, region: 'us-east-2' },
  dsqlClusterEndpoint: foundation.cluster.attrEndpoint,
  dsqlClusterArn: foundation.cluster.attrResourceArn,
  idempotencyTableName: foundation.idempotencyTable.tableName,
  policyStoreId: identity.policyStoreId,
  policyStoreArn: identity.policyStoreArn,
  userPoolId: identity.userPoolId,
  userPoolArn: identity.userPoolArn,
  webClientClientId: identity.webClientClientId,
  // ADR-0001: the hub publish boundary is the only write path to the bus.
  hubPublishUrl: `${eventHub.apiEndpoint}/tmf-api/event/v4/publish`,
  // The Cognito OAuth2 token endpoint lives on the user-pool **domain** host
  // (the delivered derivation — same shape as the product-ordering stack).
  authTokenEndpoint: `https://${USER_POOL_DOMAIN}.auth.us-east-2.amazoncognito.com/oauth2/token`,
  // ADR-0004: the dedicated inventory-sync M2M publisher client id, consumed
  // from the ComponentIdentities registry (GALAXY_M2M_CLIENT_ID + the
  // inventorySyncPublishBinding interpolation).
  m2mClientId: componentIdentities.inventorySyncClientId,
  // The submitter system client id (audience + inventorySubmitUpdate pin) — the
  // same ComponentIdentities `inventory-sync` entry for this change (the future
  // orchestration M2M client arrives with change 6; board m-0329).
  submitterClientId: componentIdentities.inventorySyncClientId,
  // D16 seam flip (add-integration-hub task 10.3; resolves board red-flag
  // m-0345): GALAXY_HUB_SEAM='http' + GALAXY_HUB_URL = this app's
  // IntegrationHub ApiUrl output — the dispatch adapter's fixed outbound
  // target (one-way edge; the hub's grants are deterministic ARNs, m-0751).
  hubApiUrl: integrationHub.apiEndpoint,
  // add-installed-base-read-and-adopt task 7.1 (design › Security and IAM,
  // D12): the product-ordering M2M client id joins the audience + is pinned by
  // the inventoryReadInstalledBase Cedar policy — the lifecycle-intake
  // installed-base read's bearer (the m-1252 per-caller-prop pattern). One-way
  // edge (InventorySync → ComponentIdentities; the registry references no
  // InventorySync output), so it cannot close a CFN cycle.
  productOrderingM2mClientId: componentIdentities.productOrderingClientId,
});

// 4i. The product-ordering stack (add-product-ordering task 7.2; design › §8):
// the TMF622 intake edge — HTTP API + router Lambda, SQS intake queue + DLQ +
// consumer Lambda (one idempotent accept module on both entries), the DSQL
// migration custom resource and its two additive Cedar policies. The dedicated
// M2M publisher client is CONSUMED from ComponentIdentities (ADR-0004); the
// intake-queue grant imports the CpqSimulator API-function role (T-17/AR-1).
// Deploy order: Foundation → Identity → ComponentIdentities → EventHub →
// ProductCatalog → CpqSimulator → ProductOrdering.
const productOrdering = new ProductOrderingStack(app, 'Galaxy-dev-ProductOrdering', {
  env: { account: process.env.CDK_DEFAULT_ACCOUNT, region: 'us-east-2' },
  dsqlClusterEndpoint: foundation.cluster.attrEndpoint,
  dsqlClusterArn: foundation.cluster.attrResourceArn,
  idempotencyTableName: foundation.idempotencyTable.tableName,
  policyStoreId: identity.policyStoreId,
  policyStoreArn: identity.policyStoreArn,
  userPoolId: identity.userPoolId,
  webClientClientId: identity.webClientClientId,
  // ADR-0001: the hub publish boundary is the only write path to the bus.
  hubPublishUrl: `${eventHub.apiEndpoint}/tmf-api/event/v4/publish`,
  // D4/ADR-0009: the catalog read base URL (endpoint + the catalog base path).
  catalogApiEndpoint: productCatalog.apiEndpoint,
  // The Cognito OAuth2 token endpoint lives on the user-pool **domain** host
  // (the delivered derivation — same shape as the cpq-simulator stack).
  authTokenEndpoint: `https://${USER_POOL_DOMAIN}.auth.us-east-2.amazoncognito.com/oauth2/token`,
  // ADR-0004: the dedicated product-ordering M2M publisher client id, consumed
  // from the ComponentIdentities registry (GALAXY_M2M_CLIENT_ID + the
  // productOrderingPublishBinding interpolation).
  m2mClientId: componentIdentities.productOrderingClientId,
  // add-orchestration: orchestration reads product orders (revision branch) + reports.
  orchestrationM2mClientId: componentIdentities.orchestrationClientId,
  // The CPQ simulator's M2M client id (audience + orderIntakeProductOrder pin)
  // and its API-function role (the scoped sqs:SendMessage grant, T-17/AR-1).
  cpqSimulatorClientId: componentIdentities.cpqSimulatorClientId,
  cpqSimulatorApiFunctionRoleArn: cpqSimulator.apiFunctionRoleArn,
  // add-service-ordering task 7.1 (D3/ADR-0015): the service-ordering M2M
  // client id joins the audience — service-ordering reads product orders with
  // its OWN dedicated M2M token (forward-caller-token), so its client id must
  // pass audience validation. Additive.
  serviceOrderingM2mClientId: componentIdentities.serviceOrderingClientId,
  // add-project-management-core (PM-DEFECT-2 / board m-0913): the
  // project-management M2M client id joins the audience — the PM event-fed
  // consumer reads product orders with its OWN dedicated M2M token (the
  // service-ordering precedent), so its client id must pass audience
  // validation. Additive.
  projectManagementM2mClientId: componentIdentities.projectManagementClientId,
  // add-intake-routing-and-agreement task 7.1 (design › Configuration):
  // GALAXY_HUB_URL — the IntegrationHub ApiUrl output (the agreement client's
  // hub `/invoke` seam base; one-way edge ProductOrdering → IntegrationHub,
  // board m-1333). The billing-bridge precedent.
  hubApiUrl: integrationHub.apiEndpoint,
  // add-notification-service task 8.2 (design › Integration › audience wiring,
  // the m-1252 lesson): the notifications M2M client id joins the audience —
  // the notifications consumer's product-order READ (the projectPm resolution
  // chain) uses its OWN dedicated M2M token, so its client id must pass
  // audience validation. The product-order read is auth-only (no Cedar — D12).
  // Additive.
  notificationsM2mClientId: componentIdentities.notificationsClientId,
  // add-installed-base-read-and-adopt task 7.3 (design › Configuration):
  // GALAXY_INVENTORY_SYNC_API_URL — the InventorySync ApiEndpoint output (the
  // lifecycle-intake installed-base read client's fixed base URL; one-way edge
  // ProductOrdering → InventorySync, consistent with the design's deploy order
  // InventorySync → ProductOrdering). The InventorySync stack is constructed
  // above (before this stack) so this reference is declaration-order-safe.
  inventorySyncApiUrl: inventorySync.apiEndpoint,
});
// add-intake-routing-and-agreement task 7.2 (board m-1333): the product-ordering
// `hub_caller` seed (in this stack, the billing-bridge pattern) inserts into the
// `hub_caller` table created by the IntegrationHub stack's migrations custom
// resource — the stack-level dependency orders ProductOrdering after
// IntegrationHub (the HubSeedStack ordering precedent).
productOrdering.addStackDependency(
  integrationHub,
  'ProductOrdering seeds the hub_caller row created by IntegrationHub migrations',
);

// 4j. The service-ordering stack (add-service-ordering task 7.2; design › §8):
// the TMF641 decomposition edge — HTTP API + router Lambda, SQS delivery queue
// + DLQ + consumer Lambda (one idempotent decomposition module on both
// entries), the DSQL migration + deploy-time hub listener registration custom
// resources and its three additive Cedar policies. The dedicated M2M publisher
// client is CONSUMED from ComponentIdentities (ADR-0004); the delivery queue
// policy is the async authorization boundary (T-17/AR-1 — the bus registration
// is the trust boundary). Deploy order: Foundation → Identity →
// ComponentIdentities → EventHub → ProductCatalog → ProductOrdering →
// ServiceCatalog → ServiceOrdering.
// assigned to a variable: add-orchestration task 7.2 consumes its apiEndpoint
// (the Orchestration stack's GALAXY_SERVICE_ORDERING_API_URL — the
// fulfillmentStatusReport receiver + service-order reads).
const serviceOrdering = new ServiceOrderingStack(app, 'Galaxy-dev-ServiceOrdering', {
  env: { account: process.env.CDK_DEFAULT_ACCOUNT, region: 'us-east-2' },
  dsqlClusterEndpoint: foundation.cluster.attrEndpoint,
  dsqlClusterArn: foundation.cluster.attrResourceArn,
  idempotencyTableName: foundation.idempotencyTable.tableName,
  // The shared dedupe table (EventHub) — the consumer's claim/release dedupe.
  dedupeTableName: eventHub.dedupeTableName,
  policyStoreId: identity.policyStoreId,
  policyStoreArn: identity.policyStoreArn,
  userPoolId: identity.userPoolId,
  webClientClientId: identity.webClientClientId,
  // ADR-0001: the hub publish boundary is the only write path to the bus; the
  // hub API endpoint is the deploy-time listener registration's target.
  hubPublishUrl: `${eventHub.apiEndpoint}/tmf-api/event/v4/publish`,
  hubApiUrl: eventHub.apiEndpoint,
  // D3/ADR-0015: the product-order read base URL (endpoint; the order-read
  // client appends /productOrder/{id}).
  productOrderingApiUrl: productOrdering.apiEndpoint,
  // D4/ADR-0015: the service-catalog read/evaluation base URL (endpoint; the
  // catalog client appends /decompositionEvaluation, /serviceSpecification/{id}).
  serviceCatalogApiUrl: serviceCatalog.apiEndpoint,
  // The Cognito OAuth2 token endpoint lives on the user-pool **domain** host
  // (the delivered derivation — same shape as the product-ordering stack).
  authTokenEndpoint: `https://${USER_POOL_DOMAIN}.auth.us-east-2.amazoncognito.com/oauth2/token`,
  // ADR-0004: the dedicated service-ordering M2M publisher client id, consumed
  // from the ComponentIdentities registry (GALAXY_M2M_CLIENT_ID + the three
  // Cedar policy interpolations).
  m2mClientId: componentIdentities.serviceOrderingClientId,
  // add-orchestration: orchestration reads service orders (plan-build trigger) + reports.
  orchestrationM2mClientId: componentIdentities.orchestrationClientId,
});

// 4j. The party simulator stack (add-party-account task 8.2; design › §8, D8,
// ADR-0008 shape): the customer source-of-truth stand-in — vendor-style data
// API (unauthenticated) + admin-protected /_sim/party control API, the
// party-simulator-state run-state table and the idempotent seed custom
// resource. NO M2M client (D8 — the simulator makes no outbound calls).
// Deploy order: ... → EventHub → PartySimulator → PartyAccount.
const partySimulator = new PartySimulatorStack(app, 'Galaxy-dev-PartySimulator', {
  env: { account: process.env.CDK_DEFAULT_ACCOUNT, region: 'us-east-2' },
  userPoolId: identity.userPoolId,
  webClientClientId: identity.webClientClientId,
});

// 4k. The party-account stack (add-party-account task 8.3; design › §9): the
// customer/party/billing-account reference registry — API router + SQS
// consumer + scheduled sync entry, the commands queue + DLQ, the sweep
// schedule, the DSQL-migration custom resource and the additive Cedar
// policies (the five named policies + the D9 publish binding). The M2M
// publisher client is CONSUMED from ComponentIdentities (ADR-0004/D9);
// PARTY_SYSTEM_BASE_URL is the PartySimulator API endpoint (D10). Deploy
// order: Foundation → Identity → ComponentIdentities → EventHub →
// PartySimulator → PartyAccount.
const partyAccount = new PartyAccountStack(app, 'Galaxy-dev-PartyAccount', {
  env: { account: process.env.CDK_DEFAULT_ACCOUNT, region: 'us-east-2' },
  dsqlClusterEndpoint: foundation.cluster.attrEndpoint,
  dsqlClusterArn: foundation.cluster.attrResourceArn,
  idempotencyTableName: foundation.idempotencyTable.tableName,
  policyStoreId: identity.policyStoreId,
  policyStoreArn: identity.policyStoreArn,
  userPoolId: identity.userPoolId,
  userPoolArn: identity.userPoolArn,
  webClientClientId: identity.webClientClientId,
  // ADR-0001: the hub publish boundary is the only write path to the bus.
  hubPublishUrl: `${eventHub.apiEndpoint}/tmf-api/event/v4/publish`,
  // ADR-0004/D9: the dedicated party-account M2M publisher client id,
  // consumed from the ComponentIdentities registry (GALAXY_M2M_CLIENT_ID +
  // the partyAccountPublishBinding interpolation).
  m2mClientId: componentIdentities.partyAccountClientId,
  // TM-PA-01: the product-ordering M2M client id — the named-Client permit
  // pin for readPartyData (name/partyResolveReferenceClient) + audience.
  productOrderingM2mClientId: componentIdentities.productOrderingClientId,
  // add-project-management-core (lld-2; design D12): the project-management
  // M2M client id — the SECOND named-Client readPartyData pin
  // (name/projectManagementResolveReferenceClient; the event-fed consumer
  // resolves the order's customer with its own M2M token) + audience.
  projectManagementM2mClientId: componentIdentities.projectManagementClientId,
  // The Cognito OAuth2 token endpoint lives on the user-pool **domain** host
  // (the delivered derivation — same shape as the product-ordering stack).
  authTokenEndpoint: `https://${USER_POOL_DOMAIN}.auth.us-east-2.amazoncognito.com/oauth2/token`,
  // D10: the source-of-truth base URL the sync pulls from (fixed — no SSRF
  // surface; swapping the simulator for a live system is a config change).
  partySimulatorApiUrl: partySimulator.apiEndpoint,
});

// 4k-bis. The project-management stack (add-project-management-core task
// 7.2; design › Deployment view + §7/§8): the customer-project core — HTTP
// API + router Lambda, the event-fed consumer Lambda + SQS delivery queue +
// DLQ + ESM (the hub-registered `component=product-ordering` channel), the
// DSQL-migration + deploy-time hub-listener-registration custom resources
// and the five additive Cedar policies (the four named policies of design ›
// §5 + the registerHub grant). The dedicated M2M publisher client is
// CONSUMED from ComponentIdentities (ADR-0004); PRODUCT_ORDERING_BASE_URL is
// the ProductOrdering API endpoint (fixed — no SSRF). Deploy order:
// Foundation → Identity → ComponentIdentities → EventHub → ProjectManagement.
// assigned to a variable: add-notification-service task 8.2 consumes its
// apiEndpoint (the Notifications stack's GALAXY_PROJECT_MANAGEMENT_API_URL —
// the deadline sweep's paged project-task reads).
const projectManagement = new ProjectManagementStack(app, 'Galaxy-dev-ProjectManagement', {
  env: { account: process.env.CDK_DEFAULT_ACCOUNT, region: 'us-east-2' },
  dsqlClusterEndpoint: foundation.cluster.attrEndpoint,
  dsqlClusterArn: foundation.cluster.attrResourceArn,
  idempotencyTableName: foundation.idempotencyTable.tableName,
  // The shared dedupe table (EventHub) — the consumer's dedupe-on-eventId.
  dedupeTableName: eventHub.dedupeTableName,
  policyStoreId: identity.policyStoreId,
  policyStoreArn: identity.policyStoreArn,
  userPoolId: identity.userPoolId,
  webClientClientId: identity.webClientClientId,
  // ADR-0001: the hub publish boundary is the only write path to the bus; the
  // hub API endpoint is the deploy-time listener registration's target.
  hubPublishUrl: `${eventHub.apiEndpoint}/tmf-api/event/v4/publish`,
  hubApiUrl: eventHub.apiEndpoint,
  // The order-context read base URL (fixed — no SSRF surface; the order-read
  // client appends /productOrder/{id}).
  productOrderingApiUrl: productOrdering.apiEndpoint,
  // add-project-hierarchy-model task 7.1 (board m-4081; sibling run
  // a906c161-c9f3-453b-87ae-4bc5cc6249a0): the product-ordering M2M client id
  // joins the PM API's GALAXY_AUTH_AUDIENCE (without it the ProjectClient's
  // GET /customerProject/{id}/releaseView token 401s InvalidAudience) and pins
  // the named-Client `name/projectManagementReadProjectReleaseView` permit
  // (sourceComponent == "product-ordering"). One-way ComponentIdentities token
  // (no stack-cycle edge).
  productOrderingM2mClientId: componentIdentities.productOrderingClientId,
  // The Cognito OAuth2 token endpoint lives on the user-pool **domain** host
  // (the delivered derivation — same shape as the service-ordering stack).
  authTokenEndpoint: `https://${USER_POOL_DOMAIN}.auth.us-east-2.amazoncognito.com/oauth2/token`,
  // D12 (design › §6/§8): the customer-reference resolution base URL —
  // PARTY_ACCOUNT_BASE_URL on the consumer (PartyAccount ApiEndpoint output;
  // the client appends /galaxy/party-account/v1/reference/Customer/{id}).
  partyAccountApiUrl: partyAccount.apiEndpoint,
  // ADR-0004: the dedicated project-management M2M publisher client id,
  // consumed from the ComponentIdentities registry (GALAXY_M2M_CLIENT_ID +
  // the projectManagementPublishBinding / projectManagementRegisterHub
  // interpolations — T8).
  m2mClientId: componentIdentities.projectManagementClientId,
  // add-notification-service task 8.2 (design › Integration › audience wiring,
  // the m-1252 lesson): the notifications M2M client id joins the audience —
  // the notifications sweep's project-task READ (the deadline sweep's paged
  // GET /projectTask) uses its OWN dedicated M2M token, so its client id must
  // pass audience validation. The project-task/customerProject read is
  // audience + Cedar (readProjectData) — the Notifications stack's
  // notificationsProjectRead named-Client permit is the Cedar half (board
  // m-1143). Additive.
  notificationsM2mClientId: componentIdentities.notificationsClientId,
});

// 4k-ter. The portal-events stack (add-pm-assignment-and-checklists task 11.4;
// design › UI › Live updates + Integration › AppSync Events bridge):
// Galaxy-dev-PortalEvents — the AppSync Events API (namespaces `/projects/
// {projectId}` and `/users/{userId}/followups`), the publish-side API key
// secret (`galaxy/dev/appsync/events-api-key`, held by the bridge Lambda
// ONLY), the bridge consumer queue + DLQ + ESM and the single component-scoped
// hub listener registration (`sqs:portal-events`, `component=project-management`).
// HMAC/API-key grant boundary (TM-1): the shared events API key is publish-side
// only; browser subscriptions use the AppSync Events Lambda authorizer wired by
// task 11.5. Hub acceptance (former task 7.2): the delivered PM publish binding
// (`sourceComponent == "project-management"`, project-management-stack.ts)
// covers all project-management event types with NO new registration, listener
// or queue on the publisher side — this stack adds only the portal bridge's own
// consumer lane. Deploy order: ... → EventHub → ProjectManagement → PortalEvents
// (one-way edges: EventHub apiEndpoint + ComponentIdentities PM M2M client id;
// the stack-level dependency below carries the operator runbook's order — the
// bridge consumes project-management events).
const portalEvents = new PortalEventsStack(app, 'Galaxy-dev-PortalEvents', {
  env: { account: process.env.CDK_DEFAULT_ACCOUNT, region: 'us-east-2' },
  // The hub HTTP API endpoint (the deploy-time listener registration target).
  hubApiUrl: eventHub.apiEndpoint,
  // The Cognito client-credentials token endpoint lives on the user-pool
  // domain host (the delivered derivation — same shape as the PM stack).
  authTokenEndpoint: `https://${USER_POOL_DOMAIN}.auth.us-east-2.amazoncognito.com/oauth2/token`,
  // The delivered project-management M2M client id (ComponentIdentities): its
  // existing `projectManagementRegisterHub` Cedar permit covers the single
  // `sqs:portal-events` registration — no new Cedar policy.
  m2mClientId: componentIdentities.projectManagementClientId,
  // Task 11.5 (TM-1) subscription Lambda authorizer wiring: the shared
  // Foundation DSQL cluster for the decision-time identity-directory and
  // project-customer reads, plus the Identity pool/web-client ids for Cognito
  // JWKS verification (audience = the PKCE web client only; browser user
  // tokens, never the publish-side API key).
  dsqlClusterEndpoint: foundation.cluster.attrEndpoint,
  dsqlClusterArn: foundation.cluster.attrResourceArn,
  userPoolId: identity.userPoolId,
  webClientClientId: identity.webClientClientId,
});
portalEvents.addStackDependency(
  projectManagement,
  'PortalEvents bridges project-management events; deploy after ProjectManagement',
);

// 4l. The model-registry stack (add-model-registry task 6.2; design › §10/§11):
// the bring-your-own-model registry — API router Lambda (handler-side auth),
// the DSQL-migration custom resource and the additive modelRegistryPublishBinding
// Cedar policy in the EXISTING policy store. The five Cedar ACTIONS + the
// any-authenticated readModelRegistry permit live in the Identity stack (task
// 6.1); the admin mutations ride the delivered adminFullAccess blanket. The M2M
// publisher client is CONSUMED from ComponentIdentities (ADR-0004). Least
// privilege (T-9): the registry stores secret REFERENCES only — GetSecretValue
// is scoped to the model-secret prefix + the M2M client-secret path, and there
// is NO events:PutEvents grant (HTTP publish with the M2M bearer token). Deploy
// order: Foundation → Identity → ComponentIdentities → EventHub → ModelRegistry.
const modelRegistry = new ModelRegistryStack(app, 'Galaxy-dev-ModelRegistry', {
  env: { account: process.env.CDK_DEFAULT_ACCOUNT, region: 'us-east-2' },
  dsqlClusterEndpoint: foundation.cluster.attrEndpoint,
  dsqlClusterArn: foundation.cluster.attrResourceArn,
  policyStoreId: identity.policyStoreId,
  policyStoreArn: identity.policyStoreArn,
  userPoolId: identity.userPoolId,
  webClientClientId: identity.webClientClientId,
  // Task 6.4: the agent-runtime M2M client id joins the model-registry's
  // GALAXY_AUTH_AUDIENCE additively (profile/binding reads only; the runtime
  // identity's registry writes are refused 403).
  agentRuntimeClientId: componentIdentities.agentRuntimeClientId,
  // ADR-0001: the hub publish boundary is the only write path to the bus.
  hubPublishUrl: `${eventHub.apiEndpoint}/tmf-api/event/v4/publish`,
  // ADR-0004: the dedicated model-registry M2M publisher client id, consumed
  // from the ComponentIdentities registry (GALAXY_M2M_CLIENT_ID + the
  // modelRegistryPublishBinding interpolation).
  m2mClientId: componentIdentities.modelRegistryClientId,
  // The Cognito OAuth2 token endpoint lives on the user-pool **domain** host
  // (the delivered derivation — same shape as the party-account stack).
  authTokenEndpoint: `https://${USER_POOL_DOMAIN}.auth.us-east-2.amazoncognito.com/oauth2/token`,
});

// 4j-ter. The hub seed stack (add-integration-hub task 7.2 remainder, D16;
// board m-0744 red-flag → m-0745 factory arbitration): the `hub_caller` seed
// custom resource, moved OUT of the IntegrationHub stack into its own stack
// that depends on BOTH IntegrationHub (its migrations CR creates the
// `hub_caller` table — the stack-level dependency below orders them) and
// InventorySync (the caller callback URL + receiver-secret ARN, cross-stack
// references). The seed stays idempotent (upsert). Deploy order:
// IntegrationHub → InventorySync → HubSeed.
const hubSeed = new HubSeedStack(app, 'Galaxy-dev-HubSeed', {
  env: { account: process.env.CDK_DEFAULT_ACCOUNT, region: 'us-east-2' },
  dsqlClusterEndpoint: foundation.cluster.attrEndpoint,
  dsqlClusterArn: foundation.cluster.attrResourceArn,
  // The first caller's M2M client id (ComponentIdentities — the same id the
  // hub folds into its audience gate) + the InventorySync cross-stack
  // references (callback URL + receiver-secret ARN).
  hubCallerClientId: componentIdentities.inventorySyncClientId,
  hubCallerCallbackUrl: inventorySync.callbackUrl,
  hubCallerReceiverSecretArn: inventorySync.callbackHmacSecretArn,
});
// The `hub_caller` table is created by the IntegrationHub stack's migrations
// custom resource; the stack-level dependency orders HubSeed after
// IntegrationHub (the cross-stack replacement for the in-stack
// seedResource → migrationResource dependency the seed carried before the
// m-0745 move).
hubSeed.addStackDependency(
  integrationHub,
  'HubSeed seeds the hub_caller row created by IntegrationHub migrations',
);

// 4j-quater. The billing-bridge stack (add-nrm-simulator-and-billing-bridge
// task 8.2; design › §10): the NRM billing edge — HTTP API + router Lambda,
// SQS intake queue + DLQ + consumer Lambda + reconciliation-sweeper Lambda
// (Scheduler rate(1 minute), plain Lambda per D6), the DSQL-migration custom
// resource, the `hub_caller` seed custom resource (the HubSeedStack pattern —
// HubSeedStack itself stays the inventory-sync instance) and its four
// additive Cedar policies. The dedicated M2M publisher client is CONSUMED
// from ComponentIdentities (ADR-0004); the submitter client id is the same
// ComponentIdentities `billing-bridge` entry for this change (the m-0329
// precedent — change 6 supplies the orchestration client). The stack depends
// on IntegrationHub (GALAXY_HUB_URL from its ApiUrl output — one-way edge,
// the hub's grants are deterministic ARNs per m-0751; the `hub_caller` table
// is created by its migrations CR — the stack-level dependency below carries
// the HubSeedStack ordering precedent). Independent of NrmSimulator. Deploy
// order: Foundation → Identity → ComponentIdentities → EventHub → … →
// IntegrationHub → BillingBridge.
const billingBridge = new BillingBridgeStack(app, 'Galaxy-dev-BillingBridge', {
  env: { account: process.env.CDK_DEFAULT_ACCOUNT, region: 'us-east-2' },
  dsqlClusterEndpoint: foundation.cluster.attrEndpoint,
  dsqlClusterArn: foundation.cluster.attrResourceArn,
  idempotencyTableName: foundation.idempotencyTable.tableName,
  policyStoreId: identity.policyStoreId,
  policyStoreArn: identity.policyStoreArn,
  userPoolId: identity.userPoolId,
  userPoolArn: identity.userPoolArn,
  webClientClientId: identity.webClientClientId,
  // ADR-0001: the hub publish boundary is the only write path to the bus.
  hubPublishUrl: `${eventHub.apiEndpoint}/tmf-api/event/v4/publish`,
  // The hub seam: the fixed hub base URL (the /invoke + /poll + management
  // base — the dispatch adapter's only outbound target; no SSRF surface).
  hubUrl: integrationHub.apiEndpoint,
  // The Cognito OAuth2 token endpoint lives on the user-pool **domain** host
  // (the delivered derivation — same shape as the inventory-sync stack).
  authTokenEndpoint: `https://${USER_POOL_DOMAIN}.auth.us-east-2.amazoncognito.com/oauth2/token`,
  // ADR-0004: the dedicated billing-bridge M2M publisher client id, consumed
  // from the ComponentIdentities registry (GALAXY_M2M_CLIENT_ID + the
  // billingBridgePublishBinding / billingViewRegistry interpolations).
  m2mClientId: componentIdentities.billingBridgeClientId,
  // D12: the product-catalog API base (the billability read — fixed, no SSRF).
  productCatalogUrl: productCatalog.apiEndpoint,
  // The submitter system client id (audience + billingSubmitInstruction /
  // billingManageInstruction pins) — the same ComponentIdentities
  // `billing-bridge` entry for this change (the m-0329 precedent; change 6
  // supplies the orchestration client).
  submitterClientId: componentIdentities.billingBridgeClientId,
});
// The `hub_caller` table is created by the IntegrationHub stack's migrations
// custom resource; the stack-level dependency orders BillingBridge after
// IntegrationHub (the HubSeedStack ordering precedent — the seed CR lives in
// this stack per design › §10).
billingBridge.addStackDependency(
  integrationHub,
  'BillingBridge hub_caller seed + GALAXY_HUB_URL require IntegrationHub (migrations CR creates hub_caller)',
);

// 4j-bis. The integration-hub STUB stack (add-integration-hub task 7.3;
// design D15, ADR-0008 pattern 3 — test-scoped): a minimal contract-conformant
// vendor-like target (`services/integration-hub-stub`, backend task 6.1) so the
// real-AWS integration suite and the demo run before the change-8 simulators
// land. It consumes the hub's API endpoint (the stub signs its callbacks to
// `${hubApiEndpoint}/callbacks/integration-hub-stub`); its registry callback
// secret lives in the hub-managed namespace, so no cross-component IAM grants.
// Retired or absorbed when the change-8 Cosmos/OSO simulators land. Deploy
// order: IntegrationHub → IntegrationHubStub.
new IntegrationHubStubStack(app, 'Galaxy-dev-IntegrationHubStub', {
  env: { account: process.env.CDK_DEFAULT_ACCOUNT, region: 'us-east-2' },
  hubApiEndpoint: integrationHub.apiEndpoint,
});

// 4j. The inventory-simulator stack (add-inventory-sync task 8.3; design › §9,
// ADR-0008 shape): the inventory source-of-truth stand-in — its own HTTP API +
// router Lambda, the `/_sim/inventory` control API (authorizer seam unset —
// handler-side admin JWT), the `inventory-simulator-state` run-state table and
// the two scoped secrets (its API key + the hub-managed registry callback
// secret — TM-IS-01). The simulator has NO M2M client (a target, not a client)
// and publishes no hub events. Independent of InventorySync. Deploy order:
// Foundation → Identity → ComponentIdentities → EventHub → … →
// InventorySimulator.
new InventorySimulatorStack(app, 'Galaxy-dev-InventorySimulator', {
  env: { account: process.env.CDK_DEFAULT_ACCOUNT, region: 'us-east-2' },
  userPoolId: identity.userPoolId,
  webClientClientId: identity.webClientClientId,
});

// 4j-quinquies. The NRM-simulator stack (add-nrm-simulator-and-billing-bridge
// task 8.3; design › §9/§10, ADR-0008 shape): the NRM (billing) system
// stand-in — its own HTTP API + router Lambda, the `/_sim/nrm` control API
// (authorizer seam unset — handler-side admin JWT), the `nrm-simulator-state`
// run-state table and the two scoped secrets (its API key + the hub-managed
// registry callback secret — TM-IS-01). The simulator has NO M2M client (a
// target, not a client) and publishes no hub events. Independent of
// BillingBridge. Deploy order: Foundation → Identity → ComponentIdentities →
// EventHub → … → NrmSimulator.
new NrmSimulatorStack(app, 'Galaxy-dev-NrmSimulator', {
  env: { account: process.env.CDK_DEFAULT_ACCOUNT, region: 'us-east-2' },
  userPoolId: identity.userPoolId,
  webClientClientId: identity.webClientClientId,
});

// 4j-sexies. The orchestration stack (add-orchestration task 7.2; design ›
// Migration Plan 6): the TMF701 orchestration component — HTTP API + router
// Lambda, the plan coordinator consumer Lambda + SQS delivery queue + DLQ +
// ESM (the hub-registered `sqs:orchestration` channel, THREE deploy-time
// listener registrations), the plan-item DURABLE function (the repository's
// first Lambda Durable Functions use — ADR-0020: durable execution at
// creation, `live` alias, self-invoke rollover), the jeopardy/reconciliation
// sweeper (Scheduler rate(5 min)), the DSQL-migration custom resource and the
// four client-id-pinned Cedar policies (board m-1143: they live HERE, not in
// Identity — an Identity reference to the ComponentIdentities client id would
// close a CFN cycle). The dedicated M2M publisher client is CONSUMED from
// ComponentIdentities (ADR-0004). The TM-ORCH-03 cross-stack grant (the hub's
// SendDurableExecutionCallback* on the plan-item ARN) lives in the
// IntegrationHub stack as a deterministic ARN (board m-0751 — a token
// reference would close a CFN cycle: this stack consumes the hub's API
// endpoint as GALAXY_HUB_URL). Deploy order: Foundation → Identity →
// ComponentIdentities → EventHub → IntegrationHub → **Orchestration** (last).
const orchestration = new OrchestrationStack(app, 'Galaxy-dev-Orchestration', {
  env: { account: process.env.CDK_DEFAULT_ACCOUNT, region: 'us-east-2' },
  dsqlClusterEndpoint: foundation.cluster.attrEndpoint,
  dsqlClusterArn: foundation.cluster.attrResourceArn,
  idempotencyTableName: foundation.idempotencyTable.tableName,
  // The shared dedupe table (EventHub) — the coordinator's dedupe-on-eventId.
  dedupeTableName: eventHub.dedupeTableName,
  policyStoreId: identity.policyStoreId,
  policyStoreArn: identity.policyStoreArn,
  userPoolId: identity.userPoolId,
  webClientClientId: identity.webClientClientId,
  // ADR-0001: the hub publish boundary is the only write path to the bus; the
  // hub API endpoint is the deploy-time listener registration's target.
  hubPublishUrl: `${eventHub.apiEndpoint}/tmf-api/event/v4/publish`,
  hubApiUrl: eventHub.apiEndpoint,
  // The hub seam (ADR-0016/0017): the plan-item's /invoke + /poll target
  // (GALAXY_HUB_URL — fixed, no SSRF surface).
  hubUrl: integrationHub.apiEndpoint,
  // The upstream API base URLs (fixed — no SSRF surface): the fulfillmentStatusReport
  // receiver + service-order reads (service-ordering), the product-order reads
  // (product-ordering) and the published-pattern read (service-catalog).
  serviceOrderingApiUrl: serviceOrdering.apiEndpoint,
  productOrderingApiUrl: productOrdering.apiEndpoint,
  serviceCatalogApiUrl: serviceCatalog.apiEndpoint,
  // The Cognito OAuth2 token endpoint lives on the user-pool **domain** host
  // (the delivered derivation — same shape as the service-ordering stack).
  authTokenEndpoint: `https://${USER_POOL_DOMAIN}.auth.us-east-2.amazoncognito.com/oauth2/token`,
  // ADR-0004: the dedicated orchestration M2M publisher client id, consumed
  // from the ComponentIdentities registry (GALAXY_M2M_CLIENT_ID + the four
  // Cedar policy interpolations — board m-1143).
  m2mClientId: componentIdentities.orchestrationClientId,
});

// 4j-septies. The email-capture simulator stack (add-notification-service
// task 8.2; design › Contracts + Integration › Email transport, ADR-0028
// shape): the `capture` email transport's target — its own HTTP API + router
// Lambda, the capture API-key secret (TM-1/V-7: the capture surface is
// API-key authenticated — the endpoint is public, no VPC per §7). The inbox is
// in-memory (no DynamoDB table). NO M2M client (a target, not a client), NO
// hub events. Independent of Notifications (the Notifications consumer reads
// this stack's API endpoint as its fixed capture URL — one-way edge). Deploy
// order: Foundation → Identity → ComponentIdentities → EventHub →
// **EmailCaptureSimulator** → Notifications.
const emailCaptureSimulator = new EmailCaptureSimulatorStack(app, 'Galaxy-dev-EmailCaptureSimulator', {
  env: { account: process.env.CDK_DEFAULT_ACCOUNT, region: 'us-east-2' },
  userPoolId: identity.userPoolId,
  webClientClientId: identity.webClientClientId,
});

// 4j-octies. The notifications stack (add-notification-service task 8.1;
// design › Security and IAM + Configuration + Stack layout): the rules-as-data
// hub-event consumer + checkpointed deadline sweep — its own DEDICATED DSQL
// cluster + database + migrations CR (TM-7(b): the migrations CR is the sole
// DbConnectAdmin holder and bootstraps the custom `galaxy` role; every runtime
// role holds plain DbConnect), the two DynamoDB tables (consumed-event dedup +
// sweep run lock), the three hub delivery queues + DLQs (pre-provisioned, the
// orchestration m-1253/m-1259 pattern) + the rule-command queue + DLQ, the four
// runtime Lambdas + the seed/listener-registration/migrations CRs, the HTTP API
// (authorizer seam unset — handler-side auth), the EventBridge Scheduler rules
// (rate(1 hour) sweep, rate(1 day) retention) and the client-id-pinned Cedar
// policies (board m-1143). The M2M publisher client is CONSUMED from
// ComponentIdentities (ADR-0004); the capture transport URL is the
// EmailCaptureSimulator API endpoint (fixed — no SSRF surface). Deploy order:
// Foundation → Identity → ComponentIdentities → IdentityAccess → EventHub →
// EmailCaptureSimulator → **Notifications**.
const notifications = new NotificationsStack(app, 'Galaxy-dev-Notifications', {
  env: { account: process.env.CDK_DEFAULT_ACCOUNT, region: 'us-east-2' },
  policyStoreId: identity.policyStoreId,
  policyStoreArn: identity.policyStoreArn,
  userPoolId: identity.userPoolId,
  webClientClientId: identity.webClientClientId,
  // ADR-0001: the hub publish boundary is the only write path to the bus; the
  // hub API endpoint is the deploy-time listener registration's target + the
  // API's listener reconcile.
  hubPublishUrl: `${eventHub.apiEndpoint}/tmf-api/event/v4/publish`,
  hubApiUrl: eventHub.apiEndpoint,
  // The Cognito OAuth2 token endpoint lives on the user-pool **domain** host
  // (the delivered derivation — same shape as the product-ordering stack).
  authTokenEndpoint: `https://${USER_POOL_DOMAIN}.auth.us-east-2.amazoncognito.com/oauth2/token`,
  // The fixed upstream read URLs (the recipient resolution + the sweep task
  // reads — never caller-supplied; no SSRF surface).
  productOrderingApiUrl: productOrdering.apiEndpoint,
  projectManagementApiUrl: projectManagement.apiEndpoint,
  // add-notification-service task 8.4 (board m-2029): the identity-access API
  // endpoint comes from the Galaxy-dev-IdentityAccess split (NOT
  // identity.apiEndpoint — the API moved out of Identity so the
  // notificationsM2mClientId audience entry is cycle-free).
  identityAccessApiUrl: identityAccess.apiEndpoint,
  // ADR-0004: the dedicated notifications M2M publisher client id, consumed
  // from the ComponentIdentities registry (GALAXY_M2M_CLIENT_ID + the four
  // client-id-pinned Cedar interpolations — board m-1143).
  m2mClientId: componentIdentities.notificationsClientId,
  // The shared idempotency table (Foundation) — the API + command-consumer's
  // shared IdempotencyGateway.
  idempotencyTableName: foundation.idempotencyTable.tableName,
  // The identity-directory provider (board m-2674, ADR-0034): the SHARED
  // Foundation cluster — the identity-access directory tables
  // (assignedCustomers / supervision / audit) live there. Carried by the two
  // Cedar-deciding functions (api + command-consumer); the dedicated cluster's
  // TM-7(b) isolation is unchanged.
  foundationClusterEndpoint: foundation.cluster.attrEndpoint,
  foundationClusterArn: foundation.cluster.attrResourceArn,
  // The email-capture simulator API endpoint (the capture transport's fixed
  // target — no SSRF surface, ADR-0028).
  emailCaptureApiUrl: emailCaptureSimulator.apiEndpoint,
});

// 4j-novies. The fulfillment-simulator stacks (add-fulfillment-simulators
// tasks 7.1/7.2; design › §9 — ONE parameterized class, TWO instantiations,
// HLD D1): the Cosmos (OTT security + third-party fulfillment) and OSO
// (connectivity fulfillment) system stand-ins — each with its own HTTP API +
// router Lambda, the callback queue + DLQ + dispatcher Lambda (the ADR-0021
// two-lane delivery: fast-lane SQS + rate(1 minute) Scheduler backstop), the
// `<sys>-simulator-state` run-state table, the two scoped secrets (its API
// key + the hub-managed registry callback secret — TM-IS-01; the
// split-secret grants: the router reads the api-key only, the dispatcher the
// callback-hmac only) and the seed custom resource. The simulators have NO
// M2M client (targets, not clients — D8) and publish NO hub events.
// Independent of each other and of IntegrationHub at deploy time (the
// callback endpoint is runtime configuration — the `callbackUrl` knob).
// Deploy order: Foundation → Identity → … → CosmosSimulator · OsoSimulator
// (order free between the two).
new FulfillmentSimulatorStack(app, 'Galaxy-dev-CosmosSimulator', {
  env: { account: process.env.CDK_DEFAULT_ACCOUNT, region: 'us-east-2' },
  systemId: 'cosmos',
  userPoolId: identity.userPoolId,
  webClientClientId: identity.webClientClientId,
});

new FulfillmentSimulatorStack(app, 'Galaxy-dev-OsoSimulator', {
  env: { account: process.env.CDK_DEFAULT_ACCOUNT, region: 'us-east-2' },
  systemId: 'oso',
  userPoolId: identity.userPoolId,
  webClientClientId: identity.webClientClientId,
});

// 4z. Hosting for the two web apps (add-web-hosting, ADR-0048): a private bucket
// and a CloudFront distribution each, one web ACL, and the API paths each app
// calls. Depends on those API stacks, so nothing may depend on it: Identity and
// ProjectManagement take the app addresses from lib/web-origins.ts.
new WebHostingStack(app, 'Galaxy-dev-WebHosting', {
  env: { account: process.env.CDK_DEFAULT_ACCOUNT, region: 'us-east-2' },
  apis: {
    projectManagement: projectManagement.apiEndpoint,
    identityAccess: identityAccess.apiEndpoint,
    productOrdering: productOrdering.apiEndpoint,
    orchestration: orchestration.apiEndpoint,
    productCatalog: productCatalog.apiEndpoint,
    serviceCatalog: serviceCatalog.apiEndpoint,
    modelRegistry: modelRegistry.apiEndpoint,
  },
  eventHubApiEndpoint: eventHub.apiEndpoint,
  portalLiveChannelUrl: portalEvents.eventsRealtimeEndpoint,
  webClientClientId: identity.webClientClientId,
  documentsBucketName: DOCUMENTS_BUCKET,
  studioDist: builtApp('studio'),
  portalDist: builtApp('project-portal'),
});

// 5. Acknowledged suppressions. design.md §Nag predicted exactly one
// (AwsSolutions-APIG4), but aws-cdk-lib 2.278 + cdk-nag 3.1 produce three
// findings; each is acknowledged below with a written reason. See the
// deploy-report / handoff for the deviation note.

// 5a. APIG4 — the health probe is intentionally unauthenticated (design.md §Nag).
cdk.Validations.of(baseline.healthApi).acknowledge({
  id: 'AwsSolutions-APIG4',
  reason:
    'Health probe is intentionally unauthenticated for the add-platform-baseline change ' +
    '(recorded proposal assumption); no data, no side effects; exposure revisited in add-identity-access.',
});

// 5b. IAM4 — CDK's generated Lambda execution role attaches the AWS-managed
// AWSLambdaBasicExecutionRole policy (CloudWatch Logs write only), the standard
// minimal Lambda role. The design assumed scoped inline policies; a custom
// inline-policy role is out of scope for the baseline.
cdk.Validations.of(baseline.healthFunction).acknowledge({
  id: 'AwsSolutions-IAM4',
  reason:
    'CDK-generated Lambda execution role uses the AWS-managed AWSLambdaBasicExecutionRole ' +
    'policy (CloudWatch Logs write only), the standard minimal Lambda role; a custom ' +
    'inline-policy role is out of scope for the baseline.',
});

// 5c. L1 — Galaxy standardizes on Python 3.13 (AGENTS.md §5), but
// AwsSolutions-L1 compares against the latest runtime known to aws-cdk-lib
// 2.278 (python3.15), which Galaxy does not target.
cdk.Validations.of(baseline.healthFunction).acknowledge({
  id: 'AwsSolutions-L1',
  reason:
    'Galaxy standardizes on Python 3.13 (AGENTS.md section 5); AwsSolutions-L1 compares ' +
    'against the latest runtime known to aws-cdk-lib 2.278 (python3.15), which Galaxy does ' +
    'not target.',
});

// 6. Agent-runtime wiring (add-agent-runtime-and-mcp-gateway task 6.4; ADR-0054
// D8): Galaxy-dev-AgentRuntime consumes the Identity/ComponentIdentities
// outputs, the ProductCatalog apiEndpoint and the Notifications/ModelRegistry
// `ApiEndpoint` CfnOutput values as cross-stack exports. Additive: no other
// line in this file changes.

/** Read a stack's `CfnOutput` value back as a cross-stack export token. */
function stackApiEndpoint(stack: cdk.Stack, outputId: string): string {
  const child = stack.node.tryFindChild(outputId);
  const output = child instanceof cdk.CfnOutput ? child : undefined;
  if (output === undefined) {
    throw new Error(`missing CfnOutput '${outputId}' on ${stack.stackName}`);
  }
  return output.value;
}

new AgentRuntimeStack(app, 'Galaxy-dev-AgentRuntime', {
  env: { account: process.env.CDK_DEFAULT_ACCOUNT, region: 'us-east-2' },
  userPoolId: identity.userPoolId,
  webClientClientId: identity.webClientClientId,
  authTokenEndpoint: `https://${USER_POOL_DOMAIN}.auth.us-east-2.amazoncognito.com/oauth2/token`,
  policyStoreId: identity.policyStoreId,
  policyStoreArn: identity.policyStoreArn,
  agentRuntimeClientId: componentIdentities.agentRuntimeClientId,
  productCatalogApiEndpoint: productCatalog.apiEndpoint,
  notificationsApiEndpoint: stackApiEndpoint(notifications, 'ApiEndpoint'),
  modelRegistryApiEndpoint: stackApiEndpoint(modelRegistry, 'ApiEndpoint'),
});