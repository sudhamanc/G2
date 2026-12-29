import * as path from 'node:path';
import * as cdk from 'aws-cdk-lib';
import * as cognito from 'aws-cdk-lib/aws-cognito';
import * as iam from 'aws-cdk-lib/aws-iam';
import * as cr from 'aws-cdk-lib/custom-resources';
import * as scheduler from 'aws-cdk-lib/aws-scheduler';
import * as verifiedpermissions from 'aws-cdk-lib/aws-verifiedpermissions';
import { LambdaInvoke } from 'aws-cdk-lib/aws-scheduler-targets';
import { HttpMethod } from 'aws-cdk-lib/aws-apigatewayv2';
import { HttpLambdaIntegration } from 'aws-cdk-lib/aws-apigatewayv2-integrations';
import { CfnOutput, Duration, Tags, Validations } from 'aws-cdk-lib';
import { GalaxyHttpApi } from './constructs/galaxy-http-api';
import { GalaxyPythonFunction } from './constructs/galaxy-python-function';
import { bundledContentHash } from './cr-trigger';
import { USER_POOL_DOMAIN } from './identity-stack';
import type { Construct } from 'constructs';

/**
 * The product-catalog stack (add-product-catalog task 6.1 + deploy-fix
 * ADR-0004; design › LLD §6c — `Galaxy-dev-ProductCatalog`): the TMF620
 * product specification API (HTTP API, authorizer seam **unset** —
 * handler-side auth, D1), the product-catalog router Lambda, the DSQL-migration
 * + seed custom resources, the `catalogManager` role seed + Cognito group, and
 * the two additive Cedar policies in the **existing** Verified Permissions
 * store (`manageProductSpecification` + the publish binding, TM-02 resolution:
 * CDK `CfnPolicy` constructs interpolating the **consumed** M2M client id).
 * **add-intake-routing-and-agreement deploy-2 (additive):** a demo-content
 * `ContentSeed` custom resource (`product_catalog.seed.lambda_handler` — the
 * deterministic demo product specification the CPQ agreement-path templates +
 * demo agreements reference, design › Test design hooks). Deploy order:
 * Foundation → Identity → ComponentIdentities → EventHub → ProductCatalog.
 *
 * **ADR-0004 (deploy-fix):** the dedicated M2M publisher client is **consumed,
 * not provisioned** here — its client id comes from the `ComponentIdentities`
 * registry stack (`m2mClientId` prop), which breaks the EventHub↔ProductCatalog
 * audience cycle (board m-0076). This stack **removed** its local M2M
 * provisioner/provider/custom resource (that now lives in `ComponentIdentities`);
 * removing `Custom::GalaxyProductCatalogM2MClient` does NOT delete the client or
 * secret (the provisioner's Delete is a no-op, TM-06/T-21) — they survive and are
 * adopted by `ComponentIdentities`. The Cedar `productCatalogPublishBinding`
 * stays with this stack (the component's own authorization statement) and
 * interpolates the consumed client id.
 *
 * The event-hub touch is additive and lives in the event-hub stack itself:
 * the sweeper's `GALAXY_OUTBOX_TABLES` registry gains `product_catalog_outbox`
 * (task 6.2) and its `GALAXY_AUTH_AUDIENCE` folds in the component M2M client
 * ids (ADR-0004). Nothing else in EventHub changes.
 *
 * **add-catalog-effective-dates-and-promotion (additive, tasks 9.1/9.2):**
 * the `has`-guarded dev-only authoring forbid + the `catalogManager`
 * rollback permit (NO `approveCatalogPromotion` permit — admin-only by
 * design, see the stack comment), the expiry-sweep Lambda
 * (`product_catalog.sweep.handler`) and its `galaxy-dev-product-catalog-
 * expiry-sweep` Scheduler schedule (rate from the `expirySweepIntervalMinutes`
 * stack context, default 15).
 *
 * **add-archetype-registry (additive, task 7.2):** the API function receives
 * `GALAXY_SERVICE_CATALOG_ENDPOINT_PARAMETER` (the deployment-owned SSM
 * parameter name `/galaxy/<env>/service-catalog/api-endpoint`, `<env>` from
 * stack context default `dev`) and one read-only `ssm:GetParameter` grant on
 * that parameter's exact ARN (no wildcard, no `ssm:*`). The parameter itself
 * is created by `ServiceCatalogStack`; no other grant, secret, function or
 * API changes.
 */
export interface ProductCatalogStackProps extends cdk.StackProps {
  /** DSQL cluster endpoint (Foundation) — `GALAXY_DSQL_HOST`. */
  readonly dsqlClusterEndpoint: string;
  /** DSQL cluster ARN (Foundation) — for the `dsql:DbConnect`/`DbConnectAdmin` grants. */
  readonly dsqlClusterArn: string;
  /** Shared idempotency table name (Foundation) — `IDEMPOTENCY_TABLE_NAME`. */
  readonly idempotencyTableName: string;
  /** The EXISTING Verified Permissions policy store id (Identity) — the
   * catalog's Cedar policies are added to it, additively (design › D8). */
  readonly policyStoreId: string;
  /** The policy store's ARN (Identity) — the API role's
   * `verifiedpermissions:IsAuthorized` grant targets THIS ARN (the delivered
   * deploy-smoke lesson: never a hand-built ARN string). */
  readonly policyStoreArn: string;
  /** The Cognito user pool id (Identity) — `GALAXY_AUTH_ISSUER` + the
   * `catalogManager` group. */
  readonly userPoolId: string;
  /** The PKCE client id (Identity) — part of `GALAXY_AUTH_AUDIENCE`. */
  readonly webClientClientId: string;
  /** The hub publish-boundary URL (EventHub stack's API endpoint +
   * `/tmf-api/event/v4/publish`) — `GALAXY_HUB_PUBLISH_URL`. */
  readonly hubPublishUrl: string;
  /**
   * The dedicated product-catalog M2M publisher client id — **consumed** from
   * the `ComponentIdentities` registry stack (ADR-0004), not provisioned here.
   * A deploy-time token; `GALAXY_M2M_CLIENT_ID` + the
   * `productCatalogPublishBinding` interpolation.
   */
  readonly m2mClientId: string;
  /**
   * The product-ordering M2M client id — **consumed** from the
   * `ComponentIdentities` registry stack (ADR-0004). Additive audience entry
   * (add-product-ordering task 7.1; D4/ADR-0009): product-ordering reads the
   * catalog with its OWN dedicated M2M token (forward-caller-token pattern,
   * ADR-0005), so that client id must be in `GALAXY_AUTH_AUDIENCE` or its
   * catalog reads fail audience validation.
   */
  readonly productOrderingM2mClientId: string;
  /**
   * The billing-bridge M2M client id — **consumed** from the
   * `ComponentIdentities` registry stack (ADR-0004). Additive audience entry
   * (BB-DEV-2, board m-0865): billing-bridge's billability read (design D12)
   * is a direct M2M GET to product-catalog (auth-only, no Cedar), so that
   * client id must be in `GALAXY_AUTH_AUDIENCE` or its reads fail with
   * 401 InvalidAudience and every charge-start leg 503s.
   */
  readonly billingBridgeM2mClientId: string;
}

/** The deployed API base path (contract › servers; TMF620 v5). */
const API_BASE = '/tmf-api/productCatalogManagement/v5';
/** The dedicated M2M client secret path (Secrets Manager only; the
 * least-privilege scope for the API function's `GetSecretValue`). The client
 * itself is provisioned by the ComponentIdentities registry (ADR-0004). */
const M2M_SECRET_NAME = 'galaxy/dev/product-catalog/m2m-client-secret';

export class ProductCatalogStack extends cdk.Stack {
  /** The catalog HTTP API endpoint (consumed by ServiceCatalog — design › Configuration). */
  public readonly apiEndpoint: string;

  constructor(scope: Construct, id: string, props: ProductCatalogStackProps) {
    super(scope, id, props);

    // One stack = one component group; the aspect checks this stack-level tag.
    Tags.of(this).add('component', 'product-catalog');

    const region = this.region;
    const account = this.account;
    // add-archetype-registry task 7.2 (design › Configuration / › Security and
    // IAM): the deployment-owned SSM parameter naming the service-catalog
    // registry API base URL. `<env>` comes from stack context (default `dev`);
    // the value is the parameter NAME, not the URL (ServiceCatalogClient
    // resolves the value at runtime and validates it against the F-4 allowlist).
    const envName = this.node.tryGetContext('env') ?? 'dev';
    const serviceCatalogEndpointParameter = `/galaxy/${envName}/service-catalog/api-endpoint`;

    // ------------------------------------------------- dedicated M2M client
    // ADR-0004 (deploy-fix): the dedicated confidential publisher client is
    // CONSUMED from the ComponentIdentities registry stack — NOT provisioned
    // here. This breaks the EventHub↔ProductCatalog audience cycle (board
    // m-0076): the hub's GALAXY_AUTH_AUDIENCE lists this client id (via
    // ComponentIdentities) and this stack consumes the same id for
    // GALAXY_M2M_CLIENT_ID + the productCatalogPublishBinding. The local M2M
    // provisioner/provider/custom resource that lived here was REMOVED; removing
    // Custom::GalaxyProductCatalogM2MClient does NOT delete the client or secret
    // (the provisioner's Delete is a no-op, TM-06/T-21) — they survive and are
    // adopted by ComponentIdentities (get-or-create by client name).
    const m2mClientId = props.m2mClientId;

    // -------------------------------------------------------- Cedar policies
    // Additive policies in the EXISTING policy store (design › D8; the
    // `GalaxyIdentity::Action` namespace; `name/`-prefixed VP names per the
    // delivered ICA fix). TM-02 resolution: these are CDK `CfnPolicy`
    // constructs — NOT seed-custom-resource work. The publish binding
    // interpolates the CONSUMED `m2mClientId` (the ComponentIdentities registry
    // token, ADR-0004) into the policy text; CloudFormation resolves it at
    // deploy (the delivered `DemoPublishBinding` precedent,
    // infra/lib/event-hub-stack.ts).
    //
    // BUILD-STAGE CEDAR VERIFICATION (TM-02, the m-0015 lesson — moto cannot
    // prove this): at deploy smoke, the dedicated client publishing as
    // `urn:galaxy:product-catalog` must be ACCEPTED and the same client
    // claiming any other source component must be rejected 403 fail closed.
    const catalogManagerStatement =
      'permit(principal, action == GalaxyIdentity::Action::"manageProductSpecification", resource) ' +
      'when { principal is User && principal.roles.contains("catalogManager") };';

    const publishBindingStatement =
      `permit(principal == Client::"${m2mClientId}", ` +
      'action == GalaxyIdentity::Action::"publishEvent", resource) ' +
      'when { context.sourceComponent == "product-catalog" };';

    new verifiedpermissions.CfnPolicy(this, 'CatalogManagerManageProductSpecification', {
      policyStoreId: props.policyStoreId,
      name: 'name/catalogManagerManageProductSpecification',
      definition: { static: { statement: catalogManagerStatement } },
    });
    new verifiedpermissions.CfnPolicy(this, 'ProductCatalogPublishBinding', {
      policyStoreId: props.policyStoreId,
      name: 'name/productCatalogPublishBinding',
      definition: { static: { statement: publishBindingStatement } },
    });

    // name/productCatalogManageReferenceData — additive fail-closed Cedar
    // action for the reference-data registry (add-reference-data-management,
    // design › Security and IAM; threat-model F6/V-5). `principal is User`
    // only (delivered ICA-08 pattern): a Client principal has no `roles`, so
    // the type guard short-circuits and fails closed — no M2M system client
    // can ever mutate the registry. `admin` is also covered by the delivered
    // `adminFullAccess` blanket; naming it documents the intent (the
    // inventory-sync `manageInventoryAssignment` precedent).
    const manageReferenceDataStatement =
      'permit(principal, action == GalaxyIdentity::Action::"manageReferenceData", resource) ' +
      'when { principal is User && (principal.roles.contains("admin") ' +
      '|| principal.roles.contains("orderOperations")) };';

    new verifiedpermissions.CfnPolicy(this, 'ProductCatalogManageReferenceData', {
      policyStoreId: props.policyStoreId,
      name: 'name/productCatalogManageReferenceData',
      definition: { static: { statement: manageReferenceDataStatement } },
    });

    // name/productCatalogDevOnlyAuthoringForbid — the dev-only authoring
    // forbid (add-catalog-effective-dates-and-promotion task 9.1; design ›
    // Security and IAM policy 1; threat-model TM-01/TM-E2). **`has`-guarded,
    // fail-closed form — do NOT "simplify" it to a plain `when`:** in Cedar,
    // referencing an ABSENT context key raises an evaluation error and the
    // policy is not considered, so `when { context.environment != "dev" }`
    // would silently stop firing when the key is missing and the authoring
    // permit would apply (fail-OPEN). With the `has` guard a missing key
    // makes the `unless` condition evaluate to false (no evaluation error),
    // the forbid MATCHES, and the request denies — fail-closed rests on the
    // policy itself, not on call-site discipline: even a future route or
    // refactor that forgets `context.environment` on an authoring evaluation
    // denies instead of allowing. The handler's `authorize` wrapper still
    // asserts the key is present (503 PolicyServiceUnavailable) as
    // defense-in-depth (design › Handlers).
    const devOnlyAuthoringForbidStatement =
      'forbid(principal, action == GalaxyIdentity::Action::"manageProductSpecification", resource) ' +
      'unless { context has environment && context.environment == "dev" };';

    new verifiedpermissions.CfnPolicy(this, 'ProductCatalogDevOnlyAuthoringForbid', {
      policyStoreId: props.policyStoreId,
      name: 'name/productCatalogDevOnlyAuthoringForbid',
      definition: { static: { statement: devOnlyAuthoringForbidStatement } },
    });

    // name/productCatalogRollbackPromotion — the rollback permit (task 9.1;
    // design › Security and IAM policy 2): `catalogManager` may roll back a
    // promotion. `admin` rides the delivered `adminFullAccess` blanket.
    const rollbackPromotionStatement =
      'permit(principal, action == GalaxyIdentity::Action::"rollbackCatalogPromotion", resource) ' +
      'when { principal is User && principal.roles.contains("catalogManager") };';

    new verifiedpermissions.CfnPolicy(this, 'ProductCatalogRollbackPromotion', {
      policyStoreId: props.policyStoreId,
      name: 'name/productCatalogRollbackPromotion',
      definition: { static: { statement: rollbackPromotionStatement } },
    });

    // approveCatalogPromotion: **NO permit policy is added — deliberately.**
    // The delivered `adminFullAccess` blanket
    // (`permit(principal, action, resource) when { principal is User &&
    // principal.roles.contains("admin") }`) covers every action for platform
    // admins; every other role implicit-denies → 403. Approval independence
    // (TM-E1) rests on this absence plus the application-level self-approval
    // check (409 SelfApprovalDisallowed — Cedar cannot see the requester on
    // the request row). A future edit MUST NOT "fix" the absence by adding a
    // role-keyed permit for `approveCatalogPromotion` (design › Security and
    // IAM policy 3; threat-model TM-E1).

    // ------------------------------------------------- DSQL migrations (CR)
    // Applies the bundled product-catalog migrations (product_specification,
    // product_characteristic, product_service_link, product_spec_usage +
    // async indexes, and the product_catalog_outbox table) — byte-identical
    // copies of `services/product-catalog/migrations/` + `services/product-catalog/outbox/`,
    // proven by the lambda's parity test. Idempotent (`schema_migrations`
    // ledger).
    const migrationFunction = new GalaxyPythonFunction(this, 'MigrationFunction', {
      component: 'product-catalog',
      entry: path.join(__dirname, '..', 'lambda', 'product-catalog-migrations'),
      handler: 'galaxy_product_catalog_migrations.handler.lambda_handler',
      description: 'Galaxy product-catalog DSQL migration custom resource (add-product-catalog)',
      // 15 min (was 5): symmetric with the service-catalog migration function
      // — async index/validate jobs take 30-60 s each on the free-plan
      // cluster, so a growing migration batch can outlive a 5-minute budget
      // (the service-catalog counterpart timed out mid-batch on 2026-12-21).
      timeout: Duration.minutes(15),
      environment: {
        GALAXY_DSQL_HOST: props.dsqlClusterEndpoint,
        GALAXY_DSQL_REGION: region,
        // ICA-12: connects as the `admin` DSQL role (the delivered pattern;
        // a custom role would need a CREATE ROLE bootstrap no stack performs).
        GALAXY_DSQL_USER: 'admin',
      },
      policyStatements: [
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
      resourceType: 'Custom::GalaxyProductCatalogMigrations',
      // Content trigger (board m-2078): the hash of the bundled migration set
      // (the Lambda's shipped `src/`). CFN re-invokes a custom resource only on
      // a PROPERTY change, never on a Lambda-code-only update, so without this
      // the CR would not re-run when a change bundles new migrations into the
      // existing stack. The handler is idempotent (`schema_migrations` ledger).
      properties: { contentHash: bundledContentHash(migrationFunction.entry) },
    });

    // ------------------------------------------------------------ seed (CR)
    // Idempotent seed of the `catalogManager` system role row
    // (`identity_role`, `is_system = true`). The Cognito group is created
    // declaratively below; this custom resource only seeds the DSQL row (DML —
    // the migration custom resource runs DDL only). Depends on the migrations
    // (the ledger + the catalog tables exist before any row is inserted; the
    // `identity_role` table itself comes from the Identity stack's migrations,
    // which deploy earlier — the stack dependency orders them).
    const seedFunction = new GalaxyPythonFunction(this, 'SeedFunction', {
      component: 'product-catalog',
      entry: path.join(__dirname, '..', 'lambda', 'product-catalog-seed'),
      handler: 'galaxy_product_catalog_seed.handler.lambda_handler',
      description: 'Galaxy product-catalog seed custom resource (add-product-catalog)',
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
    const seedProvider = new cr.Provider(this, 'SeedProvider', {
      onEventHandler: seedFunction,
    });
    const seedResource = new cdk.CustomResource(this, 'Seed', {
      serviceToken: seedProvider.serviceToken,
      resourceType: 'Custom::GalaxyProductCatalogSeed',
      // Content trigger (board m-2078): re-invokes the idempotent seed when the
      // bundled seed set changes (see the Migrations CR above).
      properties: { contentHash: bundledContentHash(seedFunction.entry) },
    });
    seedResource.node.addDependency(migrationResource);

    // ------------------------------------------- demo-content seed CR (deploy-2)
    // add-intake-routing-and-agreement deploy-2 (design › Test design hooks —
    // the catalog-validation seed): the service package's idempotent
    // `product_catalog.seed` module (ContentSeed pattern — deterministic
    // UUIDv5 id 2649e528-4c24-5fdf-a6b7-995c8d204650, ACTIVE at version 1,
    // ON CONFLICT DO NOTHING; a re-seed never clobbers an edit) creates the
    // demo product specification the CPQ agreement-path templates + demo
    // agreements reference, so agreement-path orders pass product-ordering's
    // catalog validation (ADR-0009). The handler
    // `product_catalog.seed.lambda_handler` is a CFN Provider onEvent handler
    // (commit cc3e8f45). DSQL admin connect only — no secrets, no VP. Ordered
    // after the migrations resource (the catalog tables must exist first).
    const contentSeedFunction = new GalaxyPythonFunction(this, 'ContentSeedFunction', {
      component: 'product-catalog',
      entry: path.join(__dirname, '..', '..', 'services', 'product-catalog'),
      handler: 'product_catalog.seed.lambda_handler',
      description:
        'Galaxy product-catalog demo-content seed custom resource (add-intake-routing-and-agreement deploy-2)',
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
      resourceType: 'Custom::GalaxyProductCatalogContentSeed',
      // Content trigger (board m-2078): re-invokes the idempotent seed when the
      // bundled seed set changes (see the Migrations CR above).
      properties: { contentHash: bundledContentHash(contentSeedFunction.entry) },
    });
    contentSeedResource.node.addDependency(migrationResource);

    // ----------------------------------------------------- catalogManager group
    // The `catalogManager` Cognito group (additive; the identity stack's groups
    // are untouched). Created against the Identity stack's user pool (imported
    // by id). The TMF672 `role` resource maps 1:1 to these groups.
    const importedUserPool = cognito.UserPool.fromUserPoolId(
      this,
      'ImportedUserPool',
      props.userPoolId,
    );
    new cognito.UserPoolGroup(this, 'CatalogManagerGroup', {
      userPool: importedUserPool,
      groupName: 'catalogManager',
      description:
        'Galaxy catalog manager role (TMF620 product specification management; add-product-catalog)',
    });

    // --------------------------------------------------------- catalog HTTP API
    // The authorizer seam is deliberately UNSET (design › D1: handler-side
    // RS256/JWKS auth via `tmf_handler(auth=AuthConfig(...))`, so the 401 log
    // carries the request's correlation id). The stage throttle is set
    // EXPLICITLY (TM-04: rateLimit 100 / burstLimit 50) — the same values
    // identity-access and event-hub shipped.
    const catalogApi = new GalaxyHttpApi(this, 'ProductCatalogApi', {
      component: 'product-catalog',
      apiName: 'galaxy-dev-product-catalog',
      description: 'Galaxy product-catalog API (TMF620 product specifications)',
      throttle: { rateLimit: 100, burstLimit: 50 },
    });

    // The product-catalog handler Lambda (design › Handlers —
    // `product_catalog.router.handler` dispatches by path to the per-route
    // tmf_handler handlers).
    const apiFunction = new GalaxyPythonFunction(this, 'ProductCatalogApiFunction', {
      component: 'product-catalog',
      entry: path.join(__dirname, '..', '..', 'services', 'product-catalog'),
      handler: 'product_catalog.router.handler',
      description: 'Galaxy product-catalog handlers (add-product-catalog)',
      timeout: Duration.seconds(30),
      environment: {
        GALAXY_DSQL_HOST: props.dsqlClusterEndpoint,
        GALAXY_DSQL_REGION: region,
        GALAXY_DSQL_USER: 'admin',
        GALAXY_VP_POLICY_STORE_ID: props.policyStoreId,
        GALAXY_AUTH_ISSUER: `https://cognito-idp.${region}.amazonaws.com/${props.userPoolId}`,
        GALAXY_AUTH_JWKS_URL: `https://cognito-idp.${region}.amazonaws.com/${props.userPoolId}/.well-known/jwks.json`,
        // Allowed aud/client_id: the PKCE client id + the dedicated M2M client
        // id (the ComponentIdentities registry token, ADR-0004, resolved at
        // deploy) + the product-ordering M2M client id (add-product-ordering
        // task 7.1; D4/ADR-0009 — product-ordering reads the catalog with its
        // own dedicated M2M token, so its client id must pass audience
        // validation; additive, nothing else changes) + the billing-bridge M2M
        // client id (BB-DEV-2, board m-0865 — billing-bridge's billability
        // read (D12) is a direct M2M GET to product-catalog, auth-only, so its
        // client id must pass audience validation or the read 401s).
        GALAXY_AUTH_AUDIENCE: `${props.webClientClientId},${m2mClientId},${props.productOrderingM2mClientId},${props.billingBridgeM2mClientId}`,
        IDEMPOTENCY_TABLE_NAME: props.idempotencyTableName,
        // The hub publish boundary (ADR-0001): the only write path to the bus.
        GALAXY_HUB_PUBLISH_URL: props.hubPublishUrl,
        // The dedicated M2M publisher identity (ADR-0003/0004 — consumed from
        // ComponentIdentities). The client SECRET stays in Secrets Manager
        // (read at run time by m2m.py, never an env var); the token endpoint is
        // the delivered derivation from the Cognito hosted-UI domain (the
        // event-hub demo-publisher pattern).
        GALAXY_M2M_CLIENT_ID: m2mClientId,
        GALAXY_AUTH_TOKEN_ENDPOINT: `https://${USER_POOL_DOMAIN}.auth.${region}.amazoncognito.com/oauth2/token`,
        // add-archetype-registry task 7.2 (design › Configuration): the SSM
        // parameter NAME the ServiceCatalogClient resolves once per execution
        // environment for the registry API base URL (deploy-time parameter
        // created by ServiceCatalogStack; value read via the grant below).
        GALAXY_SERVICE_CATALOG_ENDPOINT_PARAMETER: serviceCatalogEndpointParameter,
        // GALAXY_POLICY_FORCE_FAIL is NEVER set here (test-only toggle).
      },
      policyStatements: [
        // DSQL (design › Security and IAM). ICA-12: the `admin` role requires
        // DbConnectAdmin; DbConnect kept as the baseline connect grant.
        new iam.PolicyStatement({
          actions: ['dsql:DbConnect', 'dsql:DbConnectAdmin'],
          resources: [props.dsqlClusterArn],
        }),
        // One fail-closed Cedar decision per mutation. The resource is the
        // policy store's ACTUAL ARN (passed from the identity stack), not a
        // hand-built string — the VP IAM check uses the store's real ARN.
        new iam.PolicyStatement({
          actions: ['verifiedpermissions:IsAuthorized'],
          resources: [props.policyStoreArn],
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
        // The dedicated M2M client secret for the hub publish call (read at
        // run time by m2m.py; the wildcard is confined to the product-catalog
        // secret path — the Secrets Manager ARN carries a random suffix).
        new iam.PolicyStatement({
          actions: ['secretsmanager:GetSecretValue'],
          resources: [
            `arn:aws:secretsmanager:${region}:${account}:secret:${M2M_SECRET_NAME}*`,
          ],
        }),
        // add-archetype-registry task 7.2 (design › Security and IAM;
        // threat-model S-6/F-4, V-6): read the deployment-owned SSM parameter
        // holding the service-catalog registry API base URL. Exact parameter
        // ARN only — no wildcard, no ssm:*. The parameter is written only by
        // CloudFormation (ServiceCatalogStack), never by a runtime role; no
        // PutParameter/DeleteParameter grant exists anywhere in this stack.
        new iam.PolicyStatement({
          actions: ['ssm:GetParameter'],
          resources: [
            `arn:aws:ssm:${region}:${account}:parameter${serviceCatalogEndpointParameter}`,
          ],
        }),
        // NO events:PutEvents grant: publication goes through the hub's HTTP
        // publish boundary (ADR-0001 — the only write path to the bus), never
        // direct IAM.
      ],
    });

    // Wire the contract route (contracts/openapi/product-catalog.yaml, base
    // path /tmf-api/productCatalogManagement/v5) to the catalog Lambda: one
    // proxy route covering every method + sub-resource (the router dispatches).
    const integration = new HttpLambdaIntegration('ProductCatalogIntegration', apiFunction);
    catalogApi.api.addRoutes({
      path: `${API_BASE}/{proxy+}`,
      methods: [HttpMethod.ANY],
      integration,
    });

    this.apiEndpoint = catalogApi.api.apiEndpoint;

    // ------------------------------------------------- expiry sweep (9.2)
    // The scheduled expiry-retirement sweep (add-catalog-effective-dates-
    // and-promotion task 9.2; design › Workflows A / ADR-0027): a plain
    // Lambda (no tmf_handler, no HTTP surface, IAM-only invocation — no JWT,
    // TM-S2), invoked by EventBridge Scheduler. The schedule rate comes from
    // the stack context `expirySweepIntervalMinutes` (default 15 — the
    // delivered event-hub sweeper Schedule pattern).
    //
    // LEAST PRIVILEGE (design › Security and IAM; TM-05/m-1802): `dsql:
    // DbConnect` + `dsql:DbConnectAdmin` on the cluster ARN (the delivered
    // ICA-12 pattern — cluster-wide admin is ACCEPTED because DSQL offers no
    // finer grant; the sweep code path performs only the › Workflows A
    // statements, so the broad grant is never exercised beyond them) +
    // `secretsmanager:GetSecretValue` confined to the component's M2M client
    // secret path (hub publish). NO `verifiedpermissions:IsAuthorized`, NO
    // Cognito/JWKS grants, NO DynamoDB (a scheduled invocation carries no
    // JWT and no idempotency key), NO SQS/S3.
    const expirySweepIntervalMinutes = Number(
      this.node.tryGetContext('expirySweepIntervalMinutes') ?? 15,
    );

    const sweepFunction = new GalaxyPythonFunction(this, 'ProductCatalogExpirySweepFunction', {
      component: 'product-catalog',
      entry: path.join(__dirname, '..', '..', 'services', 'product-catalog'),
      handler: 'product_catalog.sweep.handler',
      description: 'Galaxy product-catalog expiry sweep (add-catalog-effective-dates-and-promotion)',
      timeout: Duration.minutes(5),
      // Env per design › Configuration: DSQL + hub publish (M2M token) only.
      // NO GALAXY_AUTH_ISSUER/JWKS_URL/AUDIENCE (no inbound tokens), NO
      // IDEMPOTENCY_TABLE_NAME, NO GALAXY_VP_POLICY_STORE_ID.
      environment: {
        GALAXY_DSQL_HOST: props.dsqlClusterEndpoint,
        GALAXY_DSQL_REGION: region,
        // ICA-12: connects as the `admin` DSQL role (the delivered pattern).
        GALAXY_DSQL_USER: 'admin',
        GALAXY_HUB_PUBLISH_URL: props.hubPublishUrl,
        GALAXY_M2M_CLIENT_ID: m2mClientId,
        GALAXY_AUTH_TOKEN_ENDPOINT: `https://${USER_POOL_DOMAIN}.auth.${region}.amazoncognito.com/oauth2/token`,
      },
      policyStatements: [
        new iam.PolicyStatement({
          actions: ['dsql:DbConnect', 'dsql:DbConnectAdmin'],
          resources: [props.dsqlClusterArn],
        }),
        // The M2M client secret for the hub publish call (read at run time;
        // the wildcard is confined to the product-catalog secret path — the
        // Secrets Manager ARN carries a random suffix).
        new iam.PolicyStatement({
          actions: ['secretsmanager:GetSecretValue'],
          resources: [
            `arn:aws:secretsmanager:${region}:${account}:secret:${M2M_SECRET_NAME}*`,
          ],
        }),
      ],
    });

    const sweepTarget = new LambdaInvoke(sweepFunction);
    new scheduler.Schedule(this, 'ExpirySweepSchedule', {
      scheduleName: 'galaxy-dev-product-catalog-expiry-sweep',
      schedule: scheduler.ScheduleExpression.rate(Duration.minutes(expirySweepIntervalMinutes)),
      target: sweepTarget,
    });
    // The LambdaInvoke target creates a schedule-invocation role on the stack
    // (`SchedulerRoleForTarget-<hash>`) granting `lambda:InvokeFunction` on
    // the sweep function ARN only (TM-S2: the scheduler execution role is the
    // ONLY invoker). The trailing `:*` is how EventBridge Scheduler targets a
    // function version/alias — acknowledge the IAM5 wildcard (the delivered
    // event-hub sweeper precedent).
    for (const child of this.node.children) {
      const leaf = child.node.path.split('/').pop() ?? '';
      if (leaf.startsWith('SchedulerRoleForTarget')) {
        Validations.of(child).acknowledge({
          id: 'AwsSolutions-IAM5',
          reason:
            'EventBridge Scheduler invokes the expiry sweep via lambda:InvokeFunction on the ' +
            'function ARN with the version/alias suffix (:<name>:*); the trailing wildcard ' +
            'is how Scheduler targets a function version, not an over-broad grant ' +
            '(aws-cdk-lib aws-scheduler-targets LambdaInvoke internal role).',
        });
      }
    }

    // ---------------------------------------------------------------- outputs
    // ADR-0004: the M2M client id is NO LONGER an output of this stack — it is
    // owned (and output) by the ComponentIdentities registry stack
    // (`PublisherClientIds` / `ComponentM2mClientIdList`). This stack consumes
    // it; the catalog API endpoint is the only output here.
    new CfnOutput(this, 'ApiEndpoint', {
      value: catalogApi.api.apiEndpoint,
      description: 'Product-catalog HTTP API endpoint',
    });

    // ---------------------------------------------------------- acknowledgments
    // Documented cdk-nag suppressions (written reasons). Every finding here is
    // either a by-design choice for this showcase change (recorded in the
    // design / threat model) or a CDK custom-resources framework internal that
    // Galaxy does not control.

    // APIG4 — the catalog API authenticates in the handler (tmf_handler with
    // auth=AuthConfig(...)), not at the gateway (design › D1). The authorizer
    // seam is deliberately unset; unauthenticated requests reach the Lambda
    // (stage-throttled 100 rps / 50 burst, TM-04) and are rejected with a TMF
    // 401.
    Validations.of(catalogApi).acknowledge({
      id: 'AwsSolutions-APIG4',
      reason:
        'Handler-side JWT auth (tmf_handler auth=AuthConfig) is the decided mechanism ' +
        '(design › D1); the gateway authorizer seam is deliberately unset. ' +
        'Unauthenticated requests are throttled at the stage (rateLimit 100 / burstLimit 50, ' +
        'TM-04) and rejected with a TMF 401 in application code.',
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
    // statements (design › Security and IAM).
    const iam4Reason =
      'The Lambda execution role uses the AWS-managed AWSLambdaBasicExecutionRole policy ' +
      '(CloudWatch Logs write only), the standard minimal Lambda role, plus scoped ' +
      'least-privilege inline statements (design › Security and IAM).';
    // IAM5 — the API function's secret grant uses a trailing wildcard (Secrets
    // Manager ARNs carry a random suffix), confined to the product-catalog
    // secret path (design › Security and IAM).
    const iam5Reason =
      'Secrets Manager appends a random suffix to secret ARNs, so the secret-path grants ' +
      'use a trailing wildcard; the wildcard is confined to the galaxy/dev/product-catalog ' +
      'secret path (design › Security and IAM).';

    for (const fn of [migrationFunction, seedFunction, apiFunction, contentSeedFunction, sweepFunction]) {
      Validations.of(fn).acknowledge({ id: 'AwsSolutions-L1', reason: l1Reason });
      if (fn.role) {
        Validations.of(fn.role).acknowledge({ id: 'AwsSolutions-IAM4', reason: iam4Reason });
      }
    }
    // IAM5 only where a wildcard grant exists (the API function's and the
    // sweep function's secret grants; the M2M provisioner's wildcard grant
    // moved to ComponentIdentities, ADR-0004).
    for (const fn of [apiFunction, sweepFunction]) {
      if (fn.role) {
        Validations.of(fn.role).acknowledge({ id: 'AwsSolutions-IAM5', reason: iam5Reason });
      }
    }

    // The CDK custom-resources Provider framework Lambdas (framework-onEvent)
    // and their ServiceRoles are CDK internals Galaxy does not control: the
    // framework runtime (L1), its AWS-managed policy (IAM4), and its
    // invoke/response policy wildcards (IAM5) are all set by aws-cdk-lib's
    // custom-resources module.
    const frameworkReason =
      'CDK custom-resources Provider framework internal (aws-cdk-lib): the framework ' +
      'Lambda runtime, its AWS-managed ServiceRole policy, and its invoke/CloudFormation-' +
      'response policy are set by aws-cdk-lib, not by Galaxy.';
    for (const provider of [migrationProvider, seedProvider, contentSeedProvider]) {
      Validations.of(provider).acknowledge({ id: 'AwsSolutions-L1', reason: frameworkReason });
      Validations.of(provider).acknowledge({ id: 'AwsSolutions-IAM4', reason: frameworkReason });
      Validations.of(provider).acknowledge({ id: 'AwsSolutions-IAM5', reason: frameworkReason });
    }
  }
}