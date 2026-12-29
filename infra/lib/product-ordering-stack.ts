import * as path from 'node:path';
import * as cdk from 'aws-cdk-lib';
import * as iam from 'aws-cdk-lib/aws-iam';
import * as lambda from 'aws-cdk-lib/aws-lambda';
import * as sqs from 'aws-cdk-lib/aws-sqs';
import * as cr from 'aws-cdk-lib/custom-resources';
import * as verifiedpermissions from 'aws-cdk-lib/aws-verifiedpermissions';
import { HttpMethod } from 'aws-cdk-lib/aws-apigatewayv2';
import { HttpLambdaIntegration } from 'aws-cdk-lib/aws-apigatewayv2-integrations';
import { CfnOutput, Duration, Tags, Validations } from 'aws-cdk-lib';
import { GalaxyHttpApi } from './constructs/galaxy-http-api';
import { GalaxyPythonFunction } from './constructs/galaxy-python-function';
import { bundledContentHash } from './cr-trigger';
import type { Construct } from 'constructs';

/**
 * The product-ordering stack (add-product-ordering task 7.2; design › §8 —
 * `Galaxy-dev-ProductOrdering`): the TMF622 product-order intake edge. The
 * HTTP API (authorizer seam **unset** — handler-side auth, D1), the router
 * Lambda, the SQS intake queue + DLQ + consumer Lambda (the async entry runs
 * the SAME accept module — one idempotent handler, D2), the DSQL-migration
 * custom resource, and the two additive Cedar policies in the **existing**
 * Verified Permissions store (`orderIntakeProductOrder` granting the CPQ
 * simulator client + `productOrderingPublishBinding` pinning the publisher
 * client — CDK `CfnPolicy` constructs interpolating the **consumed** client-id
 * tokens at deploy, the delivered publish-binding precedent).
 *
 * Deploy order: Foundation → Identity → ComponentIdentities → EventHub →
 * ProductCatalog → CpqSimulator → **ProductOrdering**. CpqSimulator precedes
 * this stack only because the intake-queue grant imports the simulator's
 * API-function role ARN (`ApiFunctionRoleArn` output); the two stacks are
 * otherwise independent.
 *
 * **ADR-0004:** the dedicated M2M publisher client is **consumed, not
 * provisioned** here — its client id comes from the `ComponentIdentities`
 * registry stack (`m2mClientId` prop). The client SECRET stays in Secrets
 * Manager (`galaxy/dev/product-ordering/m2m-client-secret`), written by the
 * ComponentIdentities provisioner, read at run time by `m2m.py` from BOTH the
 * API and the consumer function (TM-PO-01), each with `GetSecretValue` scoped
 * to the secret path.
 *
 * **TM-PO-01 (resolved):** the consumer function RETAINS
 * `GALAXY_M2M_CLIENT_ID`, `GALAXY_AUTH_TOKEN_ENDPOINT`, `GALAXY_HUB_PUBLISH_URL`
 * and `GALAXY_CATALOG_API_URL` and carries the scoped `GetSecretValue` grant —
 * the shared accept module reads the M2M secret for catalog validation and
 * post-commit hub publish on the queue path too. Its env drops ONLY the
 * JWT/Cedar/idempotency vars (the queue path has no JWT/Cedar step — the queue
 * policy is the authorization boundary, T-17/AR-1).
 *
 * **T-17/AR-1 (async queue trust):** the queue is IAM-only — `SendMessage` is
 * granted ONLY to the imported CPQ simulator role (`fromRoleArn` +
 * `grantSendMessages`, never a wildcard). Messages carry no caller token, so a
 * principal with `sqs:SendMessage` could submit orders as any `externalId`;
 * accepted for the showcase with the queue policy as the control (design › §9
 * trust note; threat model T-17).
 *
 * **add-intake-routing-and-agreement (tasks 7.1/7.2, additive):** the
 * default-rule ContentSeed CR (the service-catalog pattern —
 * `product_ordering.seed.lambda_handler`), the `catalogManagerManageIntakeRules`
 * Cedar policy (the `catalogManagerManageProductSpecification` pattern),
 * `GALAXY_HUB_URL` + `GALAXY_AGREEMENT_SYSTEM_ID` on BOTH functions (the
 * shared accept module's agreement client — design › Configuration), and the
 * product-ordering `hub_caller` seed CR (the billing-bridge pattern; board
 * m-1333 — NOT the ComponentIdentities stack, which would form a CFN cycle).
 * The stack now depends on IntegrationHub (`hubApiUrl` prop + the stack-level
 * dependency in `bin/galaxy.ts` for the `hub_caller` table).
 *
 * **add-entity-audit-trail (task 7.1, additive):** `GALAXY_ASYNC_INTAKE_SYSTEM_ID`
 * on the CONSUMER function ONLY (the async intake consumer's actor identity
 * for `create` entries — design › Configuration; the sync path resolves the
 * actor from the verified caller). The matching Cedar action + role permit
 * (`viewProductOrderData`) live in the Identity stack, not here.
 */
export interface ProductOrderingStackProps extends cdk.StackProps {
  /** DSQL cluster endpoint (Foundation) — `GALAXY_DSQL_HOST`. */
  readonly dsqlClusterEndpoint: string;
  /** DSQL cluster ARN (Foundation) — for the `dsql:DbConnect`/`DbConnectAdmin` grants. */
  readonly dsqlClusterArn: string;
  /** Shared idempotency table name (Foundation) — `IDEMPOTENCY_TABLE_NAME` (API function only). */
  readonly idempotencyTableName: string;
  /** The EXISTING Verified Permissions policy store id (Identity) — the
   * stack's Cedar policies are added to it, additively (design › §5). */
  readonly policyStoreId: string;
  /** The policy store's ARN (Identity) — the API role's
   * `verifiedpermissions:IsAuthorized` grant targets THIS ARN (never a
   * hand-built ARN string — the delivered deploy-smoke lesson). */
  readonly policyStoreArn: string;
  /** The Cognito user pool id (Identity) — `GALAXY_AUTH_ISSUER`/`GALAXY_AUTH_JWKS_URL`. */
  readonly userPoolId: string;
  /** The PKCE client id (Identity) — part of `GALAXY_AUTH_AUDIENCE`. */
  readonly webClientClientId: string;
  /** The hub publish-boundary URL (EventHub) — `GALAXY_HUB_PUBLISH_URL`
   * (ADR-0001: the only write path to the bus). */
  readonly hubPublishUrl: string;
  /** The ProductCatalog API endpoint (no trailing path) — `GALAXY_CATALOG_API_URL`
   * is the endpoint + the catalog base path (the catalog read client appends
   * `/productSpecification/{id}`; D4/ADR-0009 — catalog reads are auth-only,
   * using the component's own M2M token). */
  readonly catalogApiEndpoint: string;
  /** The client-credentials token endpoint (Identity) — `GALAXY_AUTH_TOKEN_ENDPOINT`. */
  readonly authTokenEndpoint: string;
  /**
   * The dedicated product-ordering M2M publisher client id — **consumed** from
   * the `ComponentIdentities` registry stack (ADR-0004), not provisioned here.
   * A deploy-time token; `GALAXY_M2M_CLIENT_ID` + the
   * `productOrderingPublishBinding` interpolation.
   */
  readonly m2mClientId: string;
  /**
   * The CPQ simulator's dedicated M2M client id (ComponentIdentities
   * SIMULATOR_REGISTRY, ADR-0008 decision 4) — part of `GALAXY_AUTH_AUDIENCE`
   * (the simulator's sync tokens are accepted) and pinned by the
   * `orderIntakeProductOrder` Cedar policy.
   */
  readonly cpqSimulatorClientId: string;
  /**
   * The CPQ simulator API-function execution-role ARN (CpqSimulator output).
   * Imported here to grant it `sqs:SendMessage` on the intake queue ONLY
   * (T-17/AR-1 — the stub's T-5 pattern, never a wildcard); the simulator's
   * own stack grants no SQS.
   */
  readonly cpqSimulatorApiFunctionRoleArn: string;
  /**
   * The service-ordering M2M client id (ComponentIdentities PUBLISHER_REGISTRY,
   * add-service-ordering task 7.1; D3/ADR-0015) — part of
   * `GALAXY_AUTH_AUDIENCE` so service-ordering's product-order READ tokens
   * (its own dedicated M2M identity, forward-caller-token) pass audience
   * validation. Additive.
   */
  readonly serviceOrderingM2mClientId: string;
  /**
   * The project-management M2M client id (ComponentIdentities
   * PUBLISHER_REGISTRY, add-project-management-core; PM-DEFECT-2 / board
   * m-0913) — part of `GALAXY_AUTH_AUDIENCE` so the PM event-fed consumer's
   * product-order READ tokens (its own dedicated M2M identity, the
   * service-ordering precedent) pass audience validation. Additive.
   */
  readonly projectManagementM2mClientId: string;
  /**
   * The IntegrationHub stack's `ApiUrl` output (add-intake-routing-and-agreement
   * task 7.1; design › Configuration) — `GALAXY_HUB_URL` on BOTH functions: the
   * shared accept module's agreement client calls the hub `/invoke` seam on the
   * sync AND the queue path (one accept module, D2). The billing-bridge
   * precedent. A one-way cross-stack reference (ProductOrdering →
   * IntegrationHub); the hub's audience gate references ComponentIdentities,
   * never this stack, so the edge cannot close a CFN cycle.
   */
  readonly hubApiUrl: string;
  /**
   * The orchestration M2M client id (add-orchestration; ADR-0004 registry) —
   * part of `GALAXY_AUTH_AUDIENCE` so orchestration's cross-component READ
   * tokens (the plan-build trigger re-reads the product order; ADR-0015) and its
   * fulfillment-status reports pass authentication. The same cross-component
   * read pattern as the other caller client ids here.
   */
  readonly orchestrationM2mClientId: string;
  /**
   * The notifications M2M client id (add-notification-service task 8.2;
   * ComponentIdentities PUBLISHER_REGISTRY, ADR-0004) — part of
   * `GALAXY_AUTH_AUDIENCE` so the notifications consumer's product-order READ
   * tokens (the projectPm resolution chain: `orderid` → `GET /productOrder/{id}`;
   * its own dedicated M2M identity, the m-1252 pattern) pass audience
   * validation. The product-order READ path is auth-only (no Cedar — the
   * delivered D12 read handlers), so this audience entry is the whole gate.
   * Additive.
   */
  readonly notificationsM2mClientId: string;
  /**
   * The inventory-sync HTTP API endpoint (add-installed-base-read-and-adopt
   * task 7.3; design › Configuration) — `GALAXY_INVENTORY_SYNC_API_URL` on BOTH
   * the API and the consumer functions: the lifecycle-intake installed-base
   * read client's fixed base URL (the client appends
   * `/tmf-api/inventorySyncManagement/v5/installedBase/{type}Inventory/{id}`;
   * a missing value fails the validation with a clean 503 — the
   * `GALAXY_HUB_URL` precedent). One-way cross-stack reference
   * (ProductOrdering → InventorySync; InventorySync references no
   * ProductOrdering output), consistent with the design's deploy order
   * (InventorySync before ProductOrdering) — it cannot close a CFN cycle.
   */
  readonly inventorySyncApiUrl: string;
}

/** The deployed API base path (contract › servers; TMF622 v5). */
const API_BASE = '/tmf-api/productOrderingManagement/v5';
/** The product-catalog API base path (the catalog read client's base —
 * `GALAXY_CATALOG_API_URL` = endpoint + this path; D4/ADR-0009). */
const PRODUCT_CATALOG_API_BASE = '/tmf-api/productCatalogManagement/v5';
/** The dedicated M2M client secret path (Secrets Manager only; the
 * least-privilege scope for BOTH functions' `GetSecretValue` — TM-PO-01). The
 * client itself is provisioned by the ComponentIdentities registry (ADR-0004). */
const M2M_SECRET_NAME = 'galaxy/dev/product-ordering/m2m-client-secret';
/** The async intake queue + DLQ naming (design › §6). */
const INTAKE_QUEUE_NAME = 'galaxy-dev-product-ordering-intake';
/**
 * The agreement registry-entry id (add-intake-routing-and-agreement task 7.1;
 * design › Configuration — a deploy-time constant). The agreement client
 * resolves the system by this configured id through the hub `/invoke` seam
 * (`GALAXY_AGREEMENT_SYSTEM_ID`); the entry itself is seeded by
 * `scripts/register-agreement-simulator.py` (the NRM/inventory precedent),
 * NOT by CDK.
 */
const AGREEMENT_SYSTEM_ID = 'agreement-system';
/**
 * The async-intake submitting-system identity (add-entity-audit-trail task
 * 7.1; design › Configuration — a deploy-time constant). The JWT-less
 * consumer attributes async `create` entries to this identity (the CPQ
 * simulator's registered system identity, demo `cpq-sim`); the intake queue
 * is structurally pinned to the CPQ simulator's IAM role — whoever can write
 * the queue IS the CPQ simulator — so the value is never a caller-writable
 * header or message attribute (threat-model T-5/S-1). The handler's fallback
 * when unset is the component id (never anonymous). Consumer function ONLY —
 * the sync path resolves the actor from the verified caller.
 */
const ASYNC_INTAKE_SYSTEM_ID = 'cpq-sim';

export class ProductOrderingStack extends cdk.Stack {
  /**
   * The product-ordering HTTP API endpoint (add-service-ordering task 7.2:
   * the ServiceOrdering stack derives `GALAXY_PRODUCT_ORDERING_API_URL` from
   * it — D3/ADR-0015 product-order reads). A code-level exposure only: it
   * adds no resource to the template.
   */
  public readonly apiEndpoint: string;

  constructor(scope: Construct, id: string, props: ProductOrderingStackProps) {
    super(scope, id, props);

    // One stack = one component group; the aspect checks this stack-level tag.
    Tags.of(this).add('component', 'product-ordering');

    const region = this.region;
    const account = this.account;

    // add-project-hierarchy-model task 7.2 (design › Configuration › SSM
    // parameter / Environment variable / No stack-level PO → PM reference;
    // Security and IAM › SSM config seam; board m-4084; ADR-0045 revision):
    // the component-neutral SSM config seam for the `ProjectClient`. This
    // stack knows only the parameter NAME (static stack configuration); the
    // project-management stack is the SOLE writer of its value. The ARN is
    // constructed from account/region context (never taken from the
    // project-management stack — no PO → PM stack reference, so the delivered
    // deploy order stands and the CDK DependencyCycle is broken).
    const ssmEnv = this.node.tryGetContext('env') ?? 'dev';
    const projectManagementBaseUrlParamName = `/galaxy/${ssmEnv}/project-management/api-endpoint`;
    const projectManagementBaseUrlParamArn = `arn:aws:ssm:${region}:${account}:parameter${projectManagementBaseUrlParamName}`;

    // -------------------------------------------------------- Cedar policies
    // Additive policies in the EXISTING policy store (design › §5; the
    // `GalaxyIdentity::Action` namespace; `name/`-prefixed VP names per the
    // delivered ICA fix). Both interpolate the CONSUMED ComponentIdentities
    // client-id tokens (deploy-time tokens; CloudFormation resolves them at
    // deploy — the delivered `DemoPublishBinding`/`ProductCatalogPublishBinding`
    // precedent). Cross-kind confusion is default-denied: the command policy
    // names exactly one client principal; the publish binding pins the
    // publisher client to one source component.
    //
    // BUILD-STAGE CEDAR VERIFICATION (the m-0015 lesson — moto cannot prove
    // this): at deploy smoke the CPQ simulator client is ACCEPTED on commands,
    // a user without the action is denied 403, and the publisher client
    // claiming another source component is rejected at the hub boundary.
    const orderIntakeStatement =
      `permit(principal == Client::"${props.cpqSimulatorClientId}", ` +
      'action == GalaxyIdentity::Action::"manageProductOrder", resource);';

    const publishBindingStatement =
      `permit(principal == Client::"${props.m2mClientId}", ` +
      'action == GalaxyIdentity::Action::"publishEvent", resource) ' +
      'when { context.sourceComponent == "product-ordering" };';

    new verifiedpermissions.CfnPolicy(this, 'OrderIntakeProductOrder', {
      policyStoreId: props.policyStoreId,
      name: 'name/orderIntakeProductOrder',
      definition: { static: { statement: orderIntakeStatement } },
    });
    new verifiedpermissions.CfnPolicy(this, 'ProductOrderingPublishBinding', {
      policyStoreId: props.policyStoreId,
      name: 'name/productOrderingPublishBinding',
      definition: { static: { statement: publishBindingStatement } },
    });

    // add-intake-routing-and-agreement task 7.1 (design › Security and IAM):
    // the `manageIntakeRules` action — rule configuration is granted to the
    // `catalogManager` role (product ops) and admins (the delivered
    // `adminFullAccess` blanket permit covers admins; it requires
    // `principal is User`, which this role-keyed permit matches). The
    // `catalogManagerManageProductSpecification` pattern (product-catalog
    // stack). Rule READS are auth-only (no policy) — consistent with the
    // delivered read posture. The action + the two resource types
    // (`IntakeRoutingRule`, `ContractedValueValidationRule`) are registered in
    // the Identity stack's reference schema (validation OFF); a
    // customer-project-manager gets no permit → implicit deny → 403.
    const intakeRulesStatement =
      'permit(principal, action == GalaxyIdentity::Action::"manageIntakeRules", resource) ' +
      'when { principal is User && principal.roles.contains("catalogManager") };';

    new verifiedpermissions.CfnPolicy(this, 'CatalogManagerManageIntakeRules', {
      policyStoreId: props.policyStoreId,
      name: 'name/catalogManagerManageIntakeRules',
      definition: { static: { statement: intakeRulesStatement } },
    });

    // ------------------------------------------------- DSQL migrations (CR)
    // Applies the bundled product-ordering migrations (product_order,
    // product_order_item, product_order_item_relationship,
    // product_order_revision, product_order_cancellation + seven async
    // indexes, and the product_ordering_outbox table derived from py-common's
    // OUTBOX_DDL) — byte-identical copies of
    // `services/product-ordering/migrations/` + `services/product-ordering/outbox/`,
    // proven by the lambda's parity test. Idempotent (`schema_migrations`
    // ledger). The two seed custom resources below (the default-rule ContentSeed
    // and the hub_caller row) are ordered after this resource.
    const migrationFunction = new GalaxyPythonFunction(this, 'MigrationFunction', {
      component: 'product-ordering',
      entry: path.join(__dirname, '..', 'lambda', 'product-ordering-migrations'),
      handler: 'galaxy_product_ordering_migrations.handler.lambda_handler',
      description: 'Galaxy product-ordering DSQL migration custom resource (add-product-ordering)',
      timeout: Duration.minutes(5),
      environment: {
        GALAXY_DSQL_HOST: props.dsqlClusterEndpoint,
        GALAXY_DSQL_REGION: region,
        // ICA-12: connects as the `admin` DSQL role (the delivered pattern;
        // a custom role would need a CREATE ROLE bootstrap no stack performs).
        GALAXY_DSQL_USER: 'admin',
      },
      policyStatements: [
        // Migration function: DSQL connect only (design › §8 — no SQS, no VP,
        // no DynamoDB, no Secrets Manager).
        new iam.PolicyStatement({
          actions: ['dsql:DbConnect', 'dsql:DbConnectAdmin'],
          resources: [props.dsqlClusterArn],
        }),
      ],
    });
    const migrationProvider = new cr.Provider(this, 'MigrationProvider', {
      onEventHandler: migrationFunction,
    });
    const migrationResource = new cdk.CustomResource(this, 'Migrations', {
      serviceToken: migrationProvider.serviceToken,
      resourceType: 'Custom::GalaxyProductOrderingMigrations',
      // Content trigger (board m-2078): the hash of the bundled migration set
      // (the Lambda's shipped `src/` — handler + sql/). CFN re-invokes a custom
      // resource only on a PROPERTY change, never on a Lambda-code-only update,
      // so without this the CR would not re-run when a change bundles new
      // migrations into the existing stack. The handler is idempotent
      // (`schema_migrations` ledger), so a re-invocation re-applies only what is
      // missing and is a no-op otherwise.
      properties: { contentHash: bundledContentHash(migrationFunction.entry) },
    });

    // ------------------------------------------- default-rule seed CR (7.1)
    // add-intake-routing-and-agreement task 7.1 (design › Data model — D8): the
    // shipped default rule set (five routing rules + two contracted-value
    // validation rules) seeded as DSQL data through the service-catalog
    // `ContentSeed` pattern — the service package's idempotent
    // `product_ordering.seed` module (deterministic UUIDv5 ids from a fixed
    // namespace, `ON CONFLICT DO NOTHING`, `seeded = true`; a re-seed never
    // clobbers a product-ops edit). The handler `product_ordering.seed.lambda_handler`
    // is a CFN Provider onEvent handler (owned by backend-developer, task 1.2).
    // DSQL admin connect only — no secrets, no VP, no DynamoDB. Ordered after
    // the migrations resource (the rule tables must exist first).
    const contentSeedFunction = new GalaxyPythonFunction(this, 'ContentSeedFunction', {
      component: 'product-ordering',
      entry: path.join(__dirname, '..', '..', 'services', 'product-ordering'),
      handler: 'product_ordering.seed.lambda_handler',
      description:
        'Galaxy product-ordering default-rule seed custom resource (add-intake-routing-and-agreement)',
      timeout: Duration.minutes(5),
      environment: {
        GALAXY_DSQL_HOST: props.dsqlClusterEndpoint,
        GALAXY_DSQL_REGION: region,
        GALAXY_DSQL_USER: 'admin',
      },
      policyStatements: [
        new iam.PolicyStatement({
          actions: ['dsql:DbConnect', 'dsql:DbConnectAdmin'],
          resources: [props.dsqlClusterArn],
        }),
      ],
    });
    const contentSeedProvider = new cr.Provider(this, 'ContentSeedProvider', {
      onEventHandler: contentSeedFunction,
    });
    const contentSeedResource = new cdk.CustomResource(this, 'ContentSeed', {
      serviceToken: contentSeedProvider.serviceToken,
      resourceType: 'Custom::GalaxyProductOrderingContentSeed',
      // Content trigger (board m-2078): re-invokes the idempotent seed when the
      // bundled seed set changes (see the Migrations CR above).
      properties: { contentHash: bundledContentHash(contentSeedFunction.entry) },
    });
    contentSeedResource.node.addDependency(migrationResource);

    // --------------------------------------------- hub_caller seed CR (7.2)
    // add-intake-routing-and-agreement task 7.2 (design › Configuration —
    // ComponentIdentities entry; board m-1333: the billing-bridge pattern, NOT
    // the ComponentIdentities stack, which would form a CFN cycle — the
    // hub_caller table is created by the IntegrationHub migrations CR while
    // IntegrationHub's audience gate references ComponentIdentities): the
    // `hub_caller` row for product-ordering — { component: 'product-ordering',
    // client_id: <its M2M client id>, mode: 'http', callback_url: NULL (the
    // agreement read is synchronous — no callback delivery),
    // receiver_secret_arn: NULL, enabled: true }. The seed reuses the delivered
    // integration-hub-seed asset with the sync-read flag
    // (GALAXY_HUB_CALLER_SYNC_READ=true — the handler's http-mode validation
    // requires a callback URL otherwise). The row is the seam's hub_caller
    // gate (the hub resolves the caller by client_id, enabled=true); the
    // product-ordering client id ALSO joins the hub's GALAXY_AUTH_AUDIENCE
    // (bin/galaxy.ts hubAudienceClientIds — the BB-DEV-1/m-0857 lesson: without
    // it the /invoke bearer is rejected 401 InvalidAudience).
    //
    // Ordering: the `hub_caller` table is created by the IntegrationHub stack's
    // migrations custom resource; `bin/galaxy.ts` carries a stack-level
    // dependency on IntegrationHub (the HubSeedStack/billing-bridge ordering
    // precedent), so the migrations CR completes before this stack deploys.
    const hubCallerSeedFunction = new GalaxyPythonFunction(this, 'HubCallerSeedFunction', {
      component: 'product-ordering',
      entry: path.join(__dirname, '..', 'lambda', 'integration-hub-seed'),
      handler: 'galaxy_integration_hub_seed.handler.lambda_handler',
      description:
        'Galaxy product-ordering hub_caller seed custom resource (add-intake-routing-and-agreement)',
      timeout: Duration.minutes(5),
      environment: {
        GALAXY_DSQL_HOST: props.dsqlClusterEndpoint,
        GALAXY_DSQL_REGION: region,
        GALAXY_DSQL_USER: 'admin',
        GALAXY_HUB_CALLER_COMPONENT: 'product-ordering',
        GALAXY_HUB_CALLER_CLIENT_ID: props.m2mClientId,
        GALAXY_HUB_CALLER_MODE: 'http',
        // The agreement read is synchronous (rest-sync, completion sync): the
        // hub returns the result in the invoke response — no callback delivery,
        // so callback_url/receiver_secret_arn stay NULL (design › Integration).
        GALAXY_HUB_CALLER_SYNC_READ: 'true',
      },
      policyStatements: [
        // DSQL write on the shared cluster ONLY (the seed inserts/updates one
        // `hub_caller` row — no Secrets Manager, no DynamoDB, no VP, no queues).
        // ICA-12: the `admin` role requires DbConnectAdmin.
        new iam.PolicyStatement({
          actions: ['dsql:DbConnect', 'dsql:DbConnectAdmin'],
          resources: [props.dsqlClusterArn],
        }),
      ],
    });
    const hubCallerSeedProvider = new cr.Provider(this, 'HubCallerSeedProvider', {
      onEventHandler: hubCallerSeedFunction,
    });
    new cdk.CustomResource(this, 'HubCallerSeed', {
      serviceToken: hubCallerSeedProvider.serviceToken,
      resourceType: 'Custom::GalaxyProductOrderingHubCallerSeed',
      // Content trigger (board m-2078): re-invokes the idempotent hub_caller
      // seed when the bundled seed set changes (see the Migrations CR above).
      properties: { contentHash: bundledContentHash(hubCallerSeedFunction.entry) },
    });

    // --------------------------------------------------------- intake API (D1)
    // The authorizer seam is deliberately UNSET (design › D1: handler-side
    // RS256/JWKS auth via `tmf_handler(auth=AuthConfig(...))`, so the 401 log
    // carries the request's correlation id). The stage throttle is set
    // EXPLICITLY (T-20: rateLimit 100 / burstLimit 50) — the same values every
    // delivered API shipped.
    const orderingApi = new GalaxyHttpApi(this, 'ProductOrderingApi', {
      component: 'product-ordering',
      apiName: 'galaxy-dev-product-ordering',
      description: 'Galaxy product-ordering API (TMF622 product orders)',
      throttle: { rateLimit: 100, burstLimit: 50 },
    });

    // The router Lambda (design › §5 — `product_ordering.router.handler`
    // dispatches by path to the per-route tmf_handler handlers; every command
    // traverses `manageProductOrder` fail closed).
    const apiFunction = new GalaxyPythonFunction(this, 'ProductOrderingApiFunction', {
      component: 'product-ordering',
      entry: path.join(__dirname, '..', '..', 'services', 'product-ordering'),
      handler: 'product_ordering.router.handler',
      description: 'Galaxy product-ordering handlers (add-product-ordering)',
      timeout: Duration.seconds(30),
      environment: {
        GALAXY_DSQL_HOST: props.dsqlClusterEndpoint,
        GALAXY_DSQL_REGION: region,
        GALAXY_DSQL_USER: 'admin',
        GALAXY_VP_POLICY_STORE_ID: props.policyStoreId,
        GALAXY_AUTH_ISSUER: `https://cognito-idp.${region}.amazonaws.com/${props.userPoolId}`,
        GALAXY_AUTH_JWKS_URL: `https://cognito-idp.${region}.amazonaws.com/${props.userPoolId}/.well-known/jwks.json`,
        // Allowed aud/client_id: the PKCE web client id + the CPQ simulator's
        // M2M client id (design › D12 — the two accepted caller kinds; both
        // are ComponentIdentities/Identity tokens resolved at deploy) + the
        // service-ordering M2M client id (add-service-ordering task 7.1;
        // D3/ADR-0015 — service-ordering reads product orders with its OWN
        // dedicated M2M token, so its client id must pass audience
        // validation) + the project-management M2M client id
        // (add-project-management-core; PM-DEFECT-2 / board m-0913 — the PM
        // event-fed consumer reads product orders with its OWN dedicated M2M
        // token, the service-ordering precedent). Additive.
        GALAXY_AUTH_AUDIENCE: `${props.webClientClientId},${props.cpqSimulatorClientId},${props.serviceOrderingM2mClientId},${props.projectManagementM2mClientId},${props.orchestrationM2mClientId},${props.notificationsM2mClientId}`,
        IDEMPOTENCY_TABLE_NAME: props.idempotencyTableName,
        // The hub publish boundary (ADR-0001): the only write path to the bus.
        GALAXY_HUB_PUBLISH_URL: props.hubPublishUrl,
        // The catalog read base URL (fixed — no SSRF surface; the catalog read
        // client appends `/productSpecification/{id}`). D4/ADR-0009: reads
        // carry the component's OWN M2M token (catalog reads are auth-only).
        GALAXY_CATALOG_API_URL: `${props.catalogApiEndpoint}${PRODUCT_CATALOG_API_BASE}`,
        // The dedicated M2M publisher/catalog client (ADR-0003/0004 — consumed
        // from ComponentIdentities). The client SECRET stays in Secrets Manager
        // (read at run time by m2m.py, never an env var).
        GALAXY_M2M_CLIENT_ID: props.m2mClientId,
        GALAXY_AUTH_TOKEN_ENDPOINT: props.authTokenEndpoint,
        // add-intake-routing-and-agreement task 7.1 (design › Configuration):
        // the hub `/invoke` seam base (the agreement client's fixed outbound
        // target — no SSRF surface; the hub owns the guard) + the agreement
        // registry-entry id (a deploy-time constant; the entry is seeded by
        // scripts/register-agreement-simulator.py, not CDK).
        GALAXY_HUB_URL: props.hubApiUrl,
        GALAXY_AGREEMENT_SYSTEM_ID: AGREEMENT_SYSTEM_ID,
        // add-installed-base-read-and-adopt task 7.3 (design › Configuration):
        // the installed-base read client's fixed base URL (the inventory-sync
        // ApiEndpoint output; the client appends the installedBase path) + the
        // read timeout (sits below the 30 s API function budget — REV-IS-4). A
        // missing URL fails the validation with a clean 503 (the GALAXY_HUB_URL
        // precedent). Both the API and the consumer carry them (the shared
        // accept core runs the lifecycle validation on both paths).
        GALAXY_INVENTORY_SYNC_API_URL: props.inventorySyncApiUrl,
        GALAXY_INVENTORY_READ_TIMEOUT_S: '10',
        // add-project-hierarchy-model task 7.2 (design › Configuration;
        // ADR-0045 revision, board m-4084): the `ProjectClient` resolves the
        // project-management API base URL at invocation from this SSM
        // parameter NAME (static configuration; never request- or
        // event-derived — no SSRF surface). Read-only consumer; the
        // project-management stack writes the value from its own ApiEndpoint
        // output. The shared accept core runs the hierarchy-reference
        // validation on the queue path too, so the consumer carries the SAME
        // var. A missing or unreadable parameter maps to 503
        // ProjectManagementUnavailable.
        PROJECT_MANAGEMENT_BASE_URL_PARAM: projectManagementBaseUrlParamName,
        // GALAXY_POLICY_FORCE_FAIL is NEVER set here (test-only toggle).
      },
      policyStatements: [
        // DSQL (design › §8). ICA-12: the `admin` role requires DbConnectAdmin;
        // DbConnect kept as the baseline connect grant.
        new iam.PolicyStatement({
          actions: ['dsql:DbConnect', 'dsql:DbConnectAdmin'],
          resources: [props.dsqlClusterArn],
        }),
        // One fail-closed Cedar decision per command (`manageProductOrder`).
        // The resource is the policy store's ACTUAL ARN (passed from the
        // identity stack), not a hand-built string — the VP IAM check uses the
        // store's real ARN.
        new iam.PolicyStatement({
          actions: ['verifiedpermissions:IsAuthorized'],
          resources: [props.policyStoreArn],
        }),
        // The SSM config seam read (add-project-hierarchy-model task 7.2): the
        // `ProjectClient` resolves the project-management base URL from this
        // parameter at invocation — READ-ONLY, scoped to the exact parameter
        // ARN (deterministic; no wildcard; constructed from account/region
        // context, never taken from the project-management stack).
        new iam.PolicyStatement({
          actions: ['ssm:GetParameter'],
          resources: [projectManagementBaseUrlParamArn],
        }),
        // Powertools idempotency: ALL FIVE verbs (the m-0015 lesson — a
        // missing verb 500s with AccessDenied at deploy smoke, add-identity-
        // access; GetItem read, PutItem in-progress, UpdateItem success/
        // failure, ConditionCheckItem conditional writes, DeleteItem cleanup).
        // Copied verbatim from the identity stack's grant.
        new iam.PolicyStatement({
          actions: [
            'dynamodb:GetItem',
            'dynamodb:PutItem',
            'dynamodb:UpdateItem',
            'dynamodb:ConditionCheckItem',
            'dynamodb:DeleteItem',
          ],
          resources: [
            `arn:aws:dynamodb:${region}:${account}:table/${props.idempotencyTableName}`,
          ],
        }),
        // The dedicated M2M client secret (read at run time by m2m.py from
        // BOTH functions — TM-PO-01). The wildcard is confined to the
        // product-ordering secret path (Secrets Manager ARNs carry a random
        // suffix).
        new iam.PolicyStatement({
          actions: ['secretsmanager:GetSecretValue'],
          resources: [
            `arn:aws:secretsmanager:${region}:${account}:secret:${M2M_SECRET_NAME}*`,
          ],
        }),
        // NO SQS grant (design › §8 — the API function never touches the
        // queue) and NO events:PutEvents grant: publication goes through the
        // hub's HTTP publish boundary (ADR-0001), never direct IAM.
      ],
    });

    // Wire the contract route (contracts/openapi/product-ordering.yaml, base
    // path /tmf-api/productOrderingManagement/v5) to the router Lambda: one
    // proxy route covering every method + sub-resource (the router dispatches).
    const integration = new HttpLambdaIntegration('ProductOrderingIntegration', apiFunction);
    orderingApi.api.addRoutes({
      path: `${API_BASE}/{proxy+}`,
      methods: [HttpMethod.ANY],
      integration,
    });

    // --------------------------------------------- intake queue + DLQ + ESM (§6)
    // The async entry: a standard SQS queue (+ DLQ, maxReceiveCount 5 —
    // AGENTS.md §2.4) and the consumer Lambda (SQS event source) running the
    // SAME accept module as the sync endpoint (one idempotent handler; the
    // required `externalId` message attribute makes redelivery safety
    // universal — TM-PO-02).
    const intakeDlq = new sqs.Queue(this, 'IntakeDlq', {
      queueName: `${INTAKE_QUEUE_NAME}-dlq`,
      retentionPeriod: Duration.days(14),
    });
    const intakeQueue = new sqs.Queue(this, 'IntakeQueue', {
      queueName: INTAKE_QUEUE_NAME,
      retentionPeriod: Duration.days(4),
      // The ESM's visibility timeout must exceed the worst-case batch
      // invocation: batch 10 × the consumer's 60 s timeout = 600 s ceiling;
      // 300 s covers the realistic case (catalog reads bounded at 2 s connect
      // + 5 s read per message) and a redelivered in-flight message is safe —
      // UNIQUE(external_id) is the complete redelivery guard (TM-PO-02).
      visibilityTimeout: Duration.seconds(300),
      deadLetterQueue: { queue: intakeDlq, maxReceiveCount: 5 },
    });

    // SSL-only enforcement (AwsSolutions-SQS4): deny any non-TLS request. The
    // simulator's SendMessage and the ESM both use HTTPS, so this never blocks
    // a legitimate caller.
    intakeQueue.addToResourcePolicy(
      new iam.PolicyStatement({
        effect: iam.Effect.DENY,
        principals: [new iam.AnyPrincipal()],
        actions: ['sqs:*'],
        resources: [intakeQueue.queueArn],
        conditions: { Bool: { 'aws:SecureTransport': 'false' } },
      }),
    );

    // The consumer Lambda (design › §6 — `product_ordering.consumer.handler`,
    // the SQS event-source entry). Env: the API function's env MINUS ONLY the
    // JWT/Cedar/idempotency vars (TM-PO-01) — it RETAINS GALAXY_M2M_CLIENT_ID,
    // GALAXY_AUTH_TOKEN_ENDPOINT, GALAXY_HUB_PUBLISH_URL and
    // GALAXY_CATALOG_API_URL, because the shared accept module reads the M2M
    // secret from Secrets Manager for catalog validation and post-commit hub
    // publish on the queue path too. No JWT/Cedar step on the queue path —
    // the queue policy is the authorization boundary (T-17/AR-1).
    const consumerFunction = new GalaxyPythonFunction(this, 'ProductOrderingConsumerFunction', {
      component: 'product-ordering',
      entry: path.join(__dirname, '..', '..', 'services', 'product-ordering'),
      handler: 'product_ordering.consumer.handler',
      description: 'Galaxy product-ordering async consumer (add-product-ordering)',
      // Batch 10 × per-message work (catalog reads bounded 2 s + 5 s, DSQL
      // transactions): 60 s gives the batch headroom inside one invocation.
      timeout: Duration.seconds(60),
      environment: {
        GALAXY_DSQL_HOST: props.dsqlClusterEndpoint,
        GALAXY_DSQL_REGION: region,
        GALAXY_DSQL_USER: 'admin',
        // RETAINED (TM-PO-01): the shared accept module's catalog validation
        // + post-commit hub publish need the M2M identity on the queue path.
        GALAXY_HUB_PUBLISH_URL: props.hubPublishUrl,
        GALAXY_CATALOG_API_URL: `${props.catalogApiEndpoint}${PRODUCT_CATALOG_API_BASE}`,
        GALAXY_M2M_CLIENT_ID: props.m2mClientId,
        GALAXY_AUTH_TOKEN_ENDPOINT: props.authTokenEndpoint,
        // add-intake-routing-and-agreement task 7.1 (design › Configuration):
        // the shared accept module runs routing → catalog → agreement on the
        // queue path too (one idempotent handler, D2), so the consumer carries
        // the SAME hub-seam vars as the API function.
        GALAXY_HUB_URL: props.hubApiUrl,
        GALAXY_AGREEMENT_SYSTEM_ID: AGREEMENT_SYSTEM_ID,
        // add-entity-audit-trail task 7.1 (design › Configuration): the
        // async intake consumer's actor identity for `create` entries (the
        // consumer has no JWT; the queue is structurally pinned to the CPQ
        // simulator role; fallback when unset is the component id — never
        // anonymous). Consumer function ONLY — the sync path resolves the
        // actor from the verified caller.
        GALAXY_ASYNC_INTAKE_SYSTEM_ID: ASYNC_INTAKE_SYSTEM_ID,
        // add-installed-base-read-and-adopt task 7.3 (design › Configuration):
        // the installed-base read client's fixed base URL + the read timeout —
        // the shared accept core runs the lifecycle validation on the queue
        // path too (one idempotent handler), so the consumer carries the SAME
        // two vars as the API function.
        GALAXY_INVENTORY_SYNC_API_URL: props.inventorySyncApiUrl,
        GALAXY_INVENTORY_READ_TIMEOUT_S: '10',
        // add-project-hierarchy-model task 7.2 (design › Configuration;
        // ADR-0045 revision, board m-4084): the SSM config seam parameter
        // NAME — the shared accept core runs the hierarchy-reference
        // validation on the queue path too (one idempotent handler), so the
        // consumer carries the SAME var as the API function.
        PROJECT_MANAGEMENT_BASE_URL_PARAM: projectManagementBaseUrlParamName,
        // DROPPED (the queue path has no JWT/Cedar/idempotency step):
        // GALAXY_AUTH_ISSUER, GALAXY_AUTH_JWKS_URL, GALAXY_AUTH_AUDIENCE,
        // GALAXY_VP_POLICY_STORE_ID, IDEMPOTENCY_TABLE_NAME.
        // GALAXY_POLICY_FORCE_FAIL is NEVER set here (test-only toggle).
      },
      policyStatements: [
        // DSQL: the same cluster grants as the API function (the consumer runs
        // the same accept module — design › §8: "no DSQL-connect extras
        // beyond the same cluster grants").
        new iam.PolicyStatement({
          actions: ['dsql:DbConnect', 'dsql:DbConnectAdmin'],
          resources: [props.dsqlClusterArn],
        }),
        // The dedicated M2M client secret — the SAME scoped grant as the API
        // function (TM-PO-01): the shared accept module reads the M2M secret
        // for catalog validation and post-commit hub publish on the queue path
        // too.
        new iam.PolicyStatement({
          actions: ['secretsmanager:GetSecretValue'],
          resources: [
            `arn:aws:secretsmanager:${region}:${account}:secret:${M2M_SECRET_NAME}*`,
          ],
        }),
        // The SSM config seam read — the SAME read-only exact-ARN grant as
        // the API function (add-project-hierarchy-model task 7.2): the shared
        // accept core resolves the project-management base URL on the queue
        // path too.
        new iam.PolicyStatement({
          actions: ['ssm:GetParameter'],
          resources: [projectManagementBaseUrlParamArn],
        }),
        // NO VP, NO DynamoDB (no gateway on the queue path), NO JWT
        // verification (design › §8). SQS consume is granted below via
        // grantConsumeMessages (queue + DLQ).
      ],
    });

    // The consumer's ESM grants: ReceiveMessage/DeleteMessage on the intake
    // queue + DLQ ONLY (design › §8). grantConsumeMessages grants exactly
    // those two verbs per queue.
    intakeQueue.grantConsumeMessages(consumerFunction);
    intakeDlq.grantConsumeMessages(consumerFunction);

    // The event source mapping (design › §6: batch size 10,
    // ReportBatchItemFailures — one bad message must not redeliver the whole
    // batch).
    new lambda.EventSourceMapping(this, 'ProductOrderingConsumerEsm', {
      eventSourceArn: intakeQueue.queueArn,
      target: consumerFunction,
      batchSize: 10,
      reportBatchItemFailures: true,
    });

    // ------------------------------------------- cross-stack SQS grant (T-17/AR-1)
    // The simulator's async channel: import the simulator's API-function role
    // (fromRoleArn) and grant it `sqs:SendMessage` on the intake queue ONLY —
    // never a wildcard (T-17/AR-1; the stub's T-5 pattern). The simulator's
    // own stack grants no SQS; the grant lands here, on the target stack,
    // least-privilege via the queue ARN. The queue policy is the authorization
    // boundary for the async entry (design › §9 trust note).
    // NOTE: the construct id differs from OrderIntakeStub's import of the same
    // role on purpose — CDK names an imported-role grant policy after its
    // logical id, so two stacks importing the role under the same id would
    // collide on the physical policy name (deploy failure, 2026-12-06).
    const simulatorRole = iam.Role.fromRoleArn(
      this,
      'CpqSimulatorApiFunctionRoleIntake',
      props.cpqSimulatorApiFunctionRoleArn,
    );
    intakeQueue.grantSendMessages(simulatorRole);

    // ---------------------------------------------------------------- outputs
    this.apiEndpoint = orderingApi.api.apiEndpoint;
    new CfnOutput(this, 'ApiEndpoint', {
      value: orderingApi.api.apiEndpoint,
      description: 'Product-ordering HTTP API endpoint (the simulator targetUrl points here)',
    });
    new CfnOutput(this, 'IntakeQueueUrl', {
      value: intakeQueue.queueUrl,
      description: 'Product-ordering async intake queue URL (the simulator async channel target)',
    });
    new CfnOutput(this, 'IntakeQueueArn', {
      value: intakeQueue.queueArn,
      description: 'Product-ordering async intake queue ARN',
    });

    // ---------------------------------------------------------- acknowledgments
    // Documented cdk-nag suppressions (written reasons), matching the
    // product-catalog / event-hub / order-intake-stub stacks.

    // APIG4 — the API authenticates in the handler (tmf_handler with
    // auth=AuthConfig(...)), not at the gateway (design › D1). The authorizer
    // seam is deliberately unset; unauthenticated requests reach the Lambda
    // (stage-throttled 100 rps / 50 burst, T-20) and are rejected with a TMF
    // 401.
    Validations.of(orderingApi).acknowledge({
      id: 'AwsSolutions-APIG4',
      reason:
        'Handler-side JWT auth (tmf_handler auth=AuthConfig) is the decided mechanism ' +
        '(design › D1); the gateway authorizer seam is deliberately unset. ' +
        'Unauthenticated requests are throttled at the stage (rateLimit 100 / burstLimit 50, ' +
        'T-20) and rejected with a TMF 401 in application code.',
    });

    // SQS4 — the DLQ is internal: only SQS's own redrive writes to it and only
    // the consumer's ESM reads from it; there is no external principal.
    // SSL-only enforcement is applied to the intake queue (the surface the
    // simulator writes to).
    Validations.of(intakeDlq).acknowledge({
      id: 'AwsSolutions-SQS4',
      reason:
        'The DLQ is internal (only SQS redrive writes to it; no external principal can ' +
        'reach it); SSL-only enforcement (aws:SecureTransport) is applied to the intake ' +
        'queue, the surface the CPQ simulator writes to (design › §6/§9).',
    });

    // L1 — Galaxy standardizes on Python 3.13 (AGENTS.md §5); AwsSolutions-L1
    // compares against the latest runtime known to aws-cdk-lib 2.278
    // (python3.15), which Galaxy does not target.
    const l1Reason =
      'Galaxy standardizes on Python 3.13 (AGENTS.md section 5); AwsSolutions-L1 compares ' +
      'against the latest runtime known to aws-cdk-lib 2.278 (python3.15), which Galaxy ' +
      'does not target.';
    // IAM4 — the execution roles carry the standard AWS-managed CloudWatch Logs
    // policy (AWSLambdaBasicExecutionRole) plus scoped least-privilege inline
    // statements (design › §8).
    const iam4Reason =
      'The Lambda execution role uses the AWS-managed AWSLambdaBasicExecutionRole policy ' +
      '(CloudWatch Logs write only), the standard minimal Lambda role, plus scoped ' +
      'least-privilege inline statements (design › §8).';
    // IAM5 — the API + consumer roles' secret grants use a trailing wildcard
    // (Secrets Manager ARNs carry a random suffix), confined to the
    // product-ordering secret path (TM-PO-01).
    const iam5Reason =
      'Secrets Manager appends a random suffix to secret ARNs, so the secret-path grants ' +
      'use a trailing wildcard; the wildcard is confined to the galaxy/dev/product-ordering ' +
      'secret path (design › §8; TM-PO-01).';

    for (const fn of [
      migrationFunction,
      apiFunction,
      consumerFunction,
      contentSeedFunction,
      hubCallerSeedFunction,
    ]) {
      Validations.of(fn).acknowledge({ id: 'AwsSolutions-L1', reason: l1Reason });
      if (fn.role) {
        Validations.of(fn.role).acknowledge({ id: 'AwsSolutions-IAM4', reason: iam4Reason });
      }
    }
    // IAM5 only where a wildcard grant exists (the API + consumer secret grants).
    for (const fn of [apiFunction, consumerFunction]) {
      if (fn.role) {
        Validations.of(fn.role).acknowledge({ id: 'AwsSolutions-IAM5', reason: iam5Reason });
      }
    }

    // The CDK custom-resources Provider framework Lambda + ServiceRole are
    // aws-cdk-lib internals Galaxy does not control.
    const frameworkReason =
      'CDK custom-resources Provider framework internal (aws-cdk-lib): the framework ' +
      'Lambda runtime, its AWS-managed ServiceRole policy, and its invoke/CloudFormation-' +
      'response policy are set by aws-cdk-lib, not by Galaxy.';
    for (const provider of [migrationProvider, contentSeedProvider, hubCallerSeedProvider]) {
      Validations.of(provider).acknowledge({ id: 'AwsSolutions-L1', reason: frameworkReason });
      Validations.of(provider).acknowledge({ id: 'AwsSolutions-IAM4', reason: frameworkReason });
      Validations.of(provider).acknowledge({ id: 'AwsSolutions-IAM5', reason: frameworkReason });
    }
  }
}