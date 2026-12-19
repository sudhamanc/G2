import * as path from 'node:path';
import * as cdk from 'aws-cdk-lib';
import * as cognito from 'aws-cdk-lib/aws-cognito';
import * as iam from 'aws-cdk-lib/aws-iam';
import * as cr from 'aws-cdk-lib/custom-resources';
import * as verifiedpermissions from 'aws-cdk-lib/aws-verifiedpermissions';
import { HttpMethod } from 'aws-cdk-lib/aws-apigatewayv2';
import { HttpLambdaIntegration } from 'aws-cdk-lib/aws-apigatewayv2-integrations';
import { CfnOutput, Duration, Tags, Validations } from 'aws-cdk-lib';
import { GalaxyHttpApi } from './constructs/galaxy-http-api';
import { GalaxyPythonFunction } from './constructs/galaxy-python-function';
import { bundledContentHash } from './cr-trigger';
import { USER_POOL_DOMAIN } from './identity-stack';
import type { Construct } from 'constructs';

/**
 * The service-catalog stack (add-service-catalog tasks 6.2 + 6.3; design ›
 * Security and IAM, Configuration — `Galaxy-dev-ServiceCatalog`): the TMF633
 * service specification / decomposition rule / fulfillment-pattern API (HTTP
 * API, authorizer seam **unset** — handler-side auth, D1), the service-catalog
 * router Lambda, the DSQL-migration + seed custom resources, the
 * `serviceDesigner` role seed + Cognito group, and the two additive Cedar
 * policies in the **existing** Verified Permissions store. Mirrors the
 * product-catalog stack (ADR-0003/0004): the dedicated M2M publisher client is
 * CONSUMED from the `ComponentIdentities` registry (`m2mClientId` prop).
 *
 * Deploy order: Foundation → Identity → ComponentIdentities → EventHub →
 * ProductCatalog → ServiceCatalog (it consumes the ProductCatalog API endpoint
 * for `GALAXY_PRODUCT_CATALOG_URL`).
 */
export interface ServiceCatalogStackProps extends cdk.StackProps {
  /** DSQL cluster endpoint (Foundation) — `GALAXY_DSQL_HOST`. */
  readonly dsqlClusterEndpoint: string;
  /** DSQL cluster ARN (Foundation) — `dsql:DbConnect`/`DbConnectAdmin` grants. */
  readonly dsqlClusterArn: string;
  /** Shared idempotency table name (Foundation). */
  readonly idempotencyTableName: string;
  /** The EXISTING Verified Permissions policy store id (Identity). */
  readonly policyStoreId: string;
  /** The policy store's ARN (Identity) — target of `IsAuthorized` (never a hand-built ARN). */
  readonly policyStoreArn: string;
  /** The Cognito user pool id (Identity) — issuer + the `serviceDesigner` group. */
  readonly userPoolId: string;
  /** The PKCE client id (Identity) — part of `GALAXY_AUTH_AUDIENCE`. */
  readonly webClientClientId: string;
  /** The hub publish-boundary URL (EventHub API endpoint + `/tmf-api/event/v4/publish`). */
  readonly hubPublishUrl: string;
  /** The service-catalog M2M publisher client id — consumed from ComponentIdentities (ADR-0004). */
  readonly m2mClientId: string;
  /** The ProductCatalog API endpoint (no trailing path) — `GALAXY_PRODUCT_CATALOG_URL`. */
  readonly productCatalogApiEndpoint: string;
  /**
   * The service-ordering M2M client id (ComponentIdentities PUBLISHER_REGISTRY,
   * add-service-ordering task 7.1; D4/ADR-0015) — part of
   * `GALAXY_AUTH_AUDIENCE` so service-ordering's service-catalog READ/
   * evaluation tokens (its own dedicated M2M identity, forward-caller-token)
   * pass audience validation. Additive.
   */
  readonly serviceOrderingM2mClientId: string;
  /**
   * The orchestration M2M client id (add-orchestration; ADR-0004 registry) —
   * part of `GALAXY_AUTH_AUDIENCE` so orchestration's cross-component READ
   * tokens (the plan-build trigger re-reads the service specification; ADR-0015) and its
   * fulfillment-status reports pass authentication. The same cross-component
   * read pattern as the other caller client ids here.
   */
  readonly orchestrationM2mClientId: string;

}

/** The deployed API base path (contract › servers; TMF633 v5). */
const API_BASE = '/tmf-api/serviceCatalogManagement/v5';
/** The product-catalog API base path the service-catalog client calls. */
const PRODUCT_CATALOG_API_BASE = '/tmf-api/productCatalogManagement/v5';
/** The dedicated M2M client secret path (least-privilege `GetSecretValue` scope). */
const M2M_SECRET_NAME = 'galaxy/dev/service-catalog/m2m-client-secret';
/** Stage-level non-secret configuration (design › Configuration).
 *  add-orchestration deploy dry-run: the hub-completed durable wait correlates on
 *  `<systemId>#<externalRef>` and the integration-hub stub calls back to
 *  `/callbacks/integration-hub-stub`, so a pattern's call-system step must name the
 *  hub registry id `integration-hub-stub` — added here (additive; existing patterns
 *  and data are unaffected). See board m-1251. */
const KNOWN_SYSTEMS = 'cosmos,oso,nrm,cpq,integration-hub-stub';

export class ServiceCatalogStack extends cdk.Stack {
  /** The service-catalog HTTP API endpoint. */
  public readonly apiEndpoint: string;

  constructor(scope: Construct, id: string, props: ServiceCatalogStackProps) {
    super(scope, id, props);

    // One stack = one component group; the aspect checks this stack-level tag.
    Tags.of(this).add('component', 'service-catalog');

    const region = this.region;
    const account = this.account;
    const m2mClientId = props.m2mClientId;

    // -------------------------------------------------------- Cedar policies
    // Additive policies in the EXISTING policy store (`name/`-prefixed VP
    // names; `GalaxyIdentity::Action` namespace). `catalogManager` is NOT
    // granted `manageServiceCatalog` (service-catalog spec: mutations require
    // the service designer role; `admin` is covered by `adminFullAccess`).
    //
    // BUILD-STAGE CEDAR VERIFICATION (TM-02/m-0015 lesson — moto cannot prove
    // this): at deploy smoke the dedicated client publishing as
    // `urn:galaxy:service-catalog` must be ACCEPTED and any other source
    // component 403; a catalogManager-only user must get 403 on mutations.
    const serviceDesignerStatement =
      'permit(principal, action == GalaxyIdentity::Action::"manageServiceCatalog", resource) ' +
      'when { principal is User && principal.roles.contains("serviceDesigner") };';
    const publishBindingStatement =
      `permit(principal == Client::"${m2mClientId}", ` +
      'action == GalaxyIdentity::Action::"publishEvent", resource) ' +
      'when { context.sourceComponent == "service-catalog" };';

    new verifiedpermissions.CfnPolicy(this, 'ServiceDesignerManageServiceCatalog', {
      policyStoreId: props.policyStoreId,
      name: 'name/serviceDesignerManageServiceCatalog',
      definition: { static: { statement: serviceDesignerStatement } },
    });
    new verifiedpermissions.CfnPolicy(this, 'ServiceCatalogPublishBinding', {
      policyStoreId: props.policyStoreId,
      name: 'name/serviceCatalogPublishBinding',
      definition: { static: { statement: publishBindingStatement } },
    });

    // name/serviceCatalogManageReferenceData — additive fail-closed Cedar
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
      '|| principal.roles.contains("order-operations")) };';

    new verifiedpermissions.CfnPolicy(this, 'ServiceCatalogManageReferenceData', {
      policyStoreId: props.policyStoreId,
      name: 'name/serviceCatalogManageReferenceData',
      definition: { static: { statement: manageReferenceDataStatement } },
    });

    // ------------------------------------------------- DSQL migrations (CR)
    // Applies the bundled service-catalog migrations (spec, characteristic,
    // pattern, dry-run, rule, rule-target, rule-head + async indexes and the
    // service_catalog_outbox table) — byte-identical copies of
    // `services/service-catalog/migrations/` + `services/service-catalog/outbox/`
    // (parity-tested in the lambda package and in jest). Idempotent
    // (`schema_migrations` ledger). DSQL admin connect only.
    const migrationFunction = new GalaxyPythonFunction(this, 'MigrationFunction', {
      component: 'service-catalog',
      entry: path.join(__dirname, '..', 'lambda', 'service-catalog-migrations'),
      handler: 'galaxy_service_catalog_migrations.handler.lambda_handler',
      description: 'Galaxy service-catalog DSQL migration custom resource (add-service-catalog)',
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
    const migrationProvider = new cr.Provider(this, 'MigrationProvider', {
      onEventHandler: migrationFunction,
    });
    const migrationResource = new cdk.CustomResource(this, 'Migrations', {
      serviceToken: migrationProvider.serviceToken,
      resourceType: 'Custom::GalaxyServiceCatalogMigrations',
      // Content trigger (board m-2078): the hash of the bundled migration set
      // (the Lambda's shipped `src/`). CFN re-invokes a custom resource only on
      // a PROPERTY change, never on a Lambda-code-only update, so without this
      // the CR would not re-run when a change bundles new migrations into the
      // existing stack. The handler is idempotent (`schema_migrations` ledger).
      properties: { contentHash: bundledContentHash(migrationFunction.entry) },
    });

    // ------------------------------------------------- serviceDesigner role seed (CR)
    // Idempotent seed of the `serviceDesigner` system role row
    // (`identity_role`, `is_system = true`; same pattern as `catalogManager`).
    // The Cognito group is declarative below; this resource only seeds the DSQL row.
    const roleSeedFunction = new GalaxyPythonFunction(this, 'RoleSeedFunction', {
      component: 'service-catalog',
      entry: path.join(__dirname, '..', 'lambda', 'service-catalog-seed'),
      handler: 'galaxy_service_catalog_seed.handler.lambda_handler',
      description: 'Galaxy service-catalog serviceDesigner role seed custom resource (add-service-catalog)',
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
    const roleSeedProvider = new cr.Provider(this, 'RoleSeedProvider', {
      onEventHandler: roleSeedFunction,
    });
    const roleSeedResource = new cdk.CustomResource(this, 'RoleSeed', {
      serviceToken: roleSeedProvider.serviceToken,
      resourceType: 'Custom::GalaxyServiceCatalogRoleSeed',
      // Content trigger (board m-2078): re-invokes the idempotent seed when the
      // bundled seed set changes (see the Migrations CR above).
      properties: { contentHash: bundledContentHash(roleSeedFunction.entry) },
    });
    roleSeedResource.node.addDependency(migrationResource);

    // ------------------------------------------------- demo content seed (CR)
    // Runs the service package's idempotent `service_catalog.seed` module
    // (deterministic UUIDv5 ids; example CFS/RFS + the Act-1 pattern; no
    // outbox rows). The handler `service_catalog.seed.lambda_handler` is a CFN
    // Provider onEvent handler. DSQL admin connect only — no secrets, no VP.
    const contentSeedFunction = new GalaxyPythonFunction(this, 'ContentSeedFunction', {
      component: 'service-catalog',
      entry: path.join(__dirname, '..', '..', 'services', 'service-catalog'),
      handler: 'service_catalog.seed.lambda_handler',
      description: 'Galaxy service-catalog demo content seed custom resource (add-service-catalog)',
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
      resourceType: 'Custom::GalaxyServiceCatalogContentSeed',
      // Content trigger (board m-2078): re-invokes the idempotent seed when the
      // bundled seed set changes (see the Migrations CR above).
      properties: { contentHash: bundledContentHash(contentSeedFunction.entry) },
    });
    contentSeedResource.node.addDependency(migrationResource);

    // ------------------------------------------------ serviceDesigner group
    const importedUserPool = cognito.UserPool.fromUserPoolId(
      this,
      'ImportedUserPool',
      props.userPoolId,
    );
    new cognito.UserPoolGroup(this, 'ServiceDesignerGroup', {
      userPool: importedUserPool,
      groupName: 'serviceDesigner',
      description:
        'Galaxy service designer role (TMF633 service catalog, decomposition rules and fulfillment patterns; add-service-catalog)',
    });

    // ------------------------------------------------------- service HTTP API
    // The authorizer seam is deliberately UNSET (design › D1: handler-side
    // RS256/JWKS auth). The stage throttle is EXPLICIT (rate 100 / burst 50).
    const serviceApi = new GalaxyHttpApi(this, 'ServiceCatalogApi', {
      component: 'service-catalog',
      apiName: 'galaxy-dev-service-catalog',
      description: 'Galaxy service-catalog API (TMF633 service specifications, rules, patterns)',
      throttle: { rateLimit: 100, burstLimit: 50 },
    });

    const apiFunction = new GalaxyPythonFunction(this, 'ServiceCatalogApiFunction', {
      component: 'service-catalog',
      entry: path.join(__dirname, '..', '..', 'services', 'service-catalog'),
      handler: 'service_catalog.router.handler',
      description: 'Galaxy service-catalog handlers (add-service-catalog)',
      memorySize: 512,
      timeout: Duration.seconds(30),
      environment: {
        GALAXY_DSQL_HOST: props.dsqlClusterEndpoint,
        GALAXY_DSQL_REGION: region,
        GALAXY_DSQL_USER: 'admin',
        GALAXY_VP_POLICY_STORE_ID: props.policyStoreId,
        GALAXY_AUTH_ISSUER: `https://cognito-idp.${region}.amazonaws.com/${props.userPoolId}`,
        GALAXY_AUTH_JWKS_URL: `https://cognito-idp.${region}.amazonaws.com/${props.userPoolId}/.well-known/jwks.json`,
        // Allowed aud/client_id: the PKCE client + the dedicated M2M client +
        // the service-ordering M2M client id (add-service-ordering task 7.1;
        // D4/ADR-0015 — service-ordering reads/evaluates the service catalog
        // with its OWN dedicated M2M token, so its client id must pass
        // audience validation). Additive.
        GALAXY_AUTH_AUDIENCE: `${props.webClientClientId},${m2mClientId},${props.serviceOrderingM2mClientId},${props.orchestrationM2mClientId}`,
        IDEMPOTENCY_TABLE_NAME: props.idempotencyTableName,
        // The hub publish boundary (ADR-0001): the only write path to the bus.
        GALAXY_HUB_PUBLISH_URL: props.hubPublishUrl,
        // The dedicated M2M publisher identity (ADR-0003/0004). The client
        // SECRET stays in Secrets Manager (read at run time, never an env var).
        GALAXY_M2M_CLIENT_ID: m2mClientId,
        GALAXY_AUTH_TOKEN_ENDPOINT: `https://${USER_POOL_DOMAIN}.auth.${region}.amazoncognito.com/oauth2/token`,
        // The product-catalog API base (design › D-product-catalog client).
        GALAXY_PRODUCT_CATALOG_URL: `${props.productCatalogApiEndpoint}${PRODUCT_CATALOG_API_BASE}`,
        GALAXY_KNOWN_SYSTEMS: KNOWN_SYSTEMS,
        // GALAXY_POLICY_FORCE_FAIL is NEVER set here (test-only toggle).
      },
      policyStatements: [
        // DSQL (ICA-12: the `admin` role requires DbConnectAdmin).
        new iam.PolicyStatement({
          actions: ['dsql:DbConnect', 'dsql:DbConnectAdmin'],
          resources: [props.dsqlClusterArn],
        }),
        // One fail-closed Cedar decision per mutation / dry run, on the store's
        // ACTUAL ARN (passed from the identity stack).
        new iam.PolicyStatement({
          actions: ['verifiedpermissions:IsAuthorized'],
          resources: [props.policyStoreArn],
        }),
        // Powertools idempotency: ALL FIVE verbs (the m-0015 lesson).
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
        // The dedicated M2M client secret (wildcard confined to the
        // service-catalog secret path — the ARN carries a random suffix).
        new iam.PolicyStatement({
          actions: ['secretsmanager:GetSecretValue'],
          resources: [
            `arn:aws:secretsmanager:${region}:${account}:secret:${M2M_SECRET_NAME}*`,
          ],
        }),
        // NO SQS / events:PutEvents grants: publication goes through the hub's
        // HTTP publish boundary (ADR-0001), never direct IAM.
      ],
    });

    const integration = new HttpLambdaIntegration('ServiceCatalogIntegration', apiFunction);
    serviceApi.api.addRoutes({
      path: `${API_BASE}/{proxy+}`,
      methods: [HttpMethod.ANY],
      integration,
    });

    this.apiEndpoint = serviceApi.api.apiEndpoint;

    // ---------------------------------------------------------------- outputs
    new CfnOutput(this, 'ApiEndpoint', {
      value: serviceApi.api.apiEndpoint,
      description: 'Service-catalog HTTP API endpoint',
    });
    new CfnOutput(this, 'M2MClientId', {
      value: m2mClientId,
      description: 'Service-catalog M2M publisher client id (from ComponentIdentities; not a secret)',
    });

    // ---------------------------------------------------------- acknowledgments
    Validations.of(serviceApi).acknowledge({
      id: 'AwsSolutions-APIG4',
      reason:
        'Handler-side JWT auth (tmf_handler auth=AuthConfig) is the decided mechanism ' +
        '(design › D1); the gateway authorizer seam is deliberately unset. ' +
        'Unauthenticated requests are throttled at the stage (rateLimit 100 / burstLimit 50) ' +
        'and rejected with a TMF 401 in application code.',
    });

    const l1Reason =
      'Galaxy standardizes on Python 3.13 (AGENTS.md section 5); AwsSolutions-L1 compares ' +
      'against the latest runtime known to aws-cdk-lib 2.278 (python3.15), which Galaxy ' +
      'does not target.';
    const iam4Reason =
      'The Lambda execution role uses the AWS-managed AWSLambdaBasicExecutionRole policy ' +
      '(CloudWatch Logs write only), the standard minimal Lambda role, plus scoped ' +
      'least-privilege inline statements (design › Security and IAM).';
    const iam5Reason =
      'Secrets Manager appends a random suffix to secret ARNs, so the secret-path grant ' +
      'uses a trailing wildcard; the wildcard is confined to the galaxy/dev/service-catalog ' +
      'secret path (design › Security and IAM).';

    const functions = [migrationFunction, roleSeedFunction, contentSeedFunction, apiFunction];
    for (const fn of functions) {
      Validations.of(fn).acknowledge({ id: 'AwsSolutions-L1', reason: l1Reason });
      if (fn.role) {
        Validations.of(fn.role).acknowledge({ id: 'AwsSolutions-IAM4', reason: iam4Reason });
      }
    }
    // IAM5 only where a wildcard grant exists (the API function's secret grant).
    if (apiFunction.role) {
      Validations.of(apiFunction.role).acknowledge({ id: 'AwsSolutions-IAM5', reason: iam5Reason });
    }

    // CDK custom-resources Provider framework internals (aws-cdk-lib).
    const frameworkReason =
      'CDK custom-resources Provider framework internal (aws-cdk-lib): the framework ' +
      'Lambda runtime, its AWS-managed ServiceRole policy, and its invoke/CloudFormation-' +
      'response policy are set by aws-cdk-lib, not by Galaxy.';
    for (const provider of [migrationProvider, roleSeedProvider, contentSeedProvider]) {
      Validations.of(provider).acknowledge({ id: 'AwsSolutions-L1', reason: frameworkReason });
      Validations.of(provider).acknowledge({ id: 'AwsSolutions-IAM4', reason: frameworkReason });
      Validations.of(provider).acknowledge({ id: 'AwsSolutions-IAM5', reason: frameworkReason });
    }
  }
}
