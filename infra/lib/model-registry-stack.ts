import * as path from 'node:path';
import * as cdk from 'aws-cdk-lib';
import * as iam from 'aws-cdk-lib/aws-iam';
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
 * The model-registry stack (add-model-registry task 6.2; design › §10/§11 —
 * `Galaxy-dev-ModelRegistry`): the bring-your-own-model registry — named
 * runtime-configuration records (profiles) that hold secret REFERENCES only
 * (never credential values), name-keyed resolution with distinguishable
 * failures, agent-to-profile bindings rebindable at runtime, an admin-gated
 * bounded connectivity probe, transactional-outbox hub events and an
 * admin-readable audit trail.
 *
 * One `GalaxyPythonFunction` (the API router, handler-side auth) behind one
 * HTTP API (authorizer seam **unset**, route `ANY /{proxy+}`), the DSQL
 * migration custom resource, and the additive `modelRegistryPublishBinding`
 * Cedar policy in the **existing** Verified Permissions store. The five Cedar
 * ACTIONS + the any-authenticated `readModelRegistry` permit live in the
 * Identity stack (task 6.1); the admin mutations ride the delivered
 * `adminFullAccess` blanket.
 *
 * Deploy order: Foundation → Identity → ComponentIdentities → EventHub →
 * **ModelRegistry**. The M2M publisher client is CONSUMED from
 * ComponentIdentities (ADR-0004), never provisioned here.
 *
 * **Least privilege (T-9, design › §10):** the API role gets `dsql:DbConnect`
 * + `dsql:DbConnectAdmin` on the cluster (ICA-12), `secretsmanager:
 * DescribeSecret` + `GetSecretValue` scoped to the platform model-secret
 * prefix (`secret:galaxy-model-*`) AND the M2M client-secret path only (no
 * wildcard secret access), `verifiedpermissions:IsAuthorized` on the policy
 * store's ACTUAL ARN, CloudWatch logs + X-Ray traces. **NO `events:PutEvents`**
 * (publication goes through the hub's HTTP publish boundary with the M2M
 * bearer token, ADR-0001), no S3, no SQS, no VPC, no always-on compute.
 *
 * **The registry stores secret REFERENCES only (T-3/R3):** resolution returns
 * ARN/config identifiers, never a credential value; the single value-touching
 * path is the admin-gated connectivity probe (D7/R2), bounded by
 * `GALAXY_CONNECTIVITY_TEST_TIMEOUT_S` (≤ 10 s) and scoped by
 * `GALAXY_MODEL_SECRET_PREFIX`.
 */
export interface ModelRegistryStackProps extends cdk.StackProps {
  /** DSQL cluster endpoint (Foundation) — `GALAXY_DSQL_HOST`. */
  readonly dsqlClusterEndpoint: string;
  /** DSQL cluster ARN (Foundation) — for the `dsql:DbConnect`/`DbConnectAdmin` grants. */
  readonly dsqlClusterArn: string;
  /** The EXISTING Verified Permissions policy store id (Identity) — the stack's publish binding is added to it, additively (design › §10). */
  readonly policyStoreId: string;
  /** The policy store's ARN (Identity) — the API role's `verifiedpermissions:IsAuthorized` grant targets THIS ARN (never a hand-built ARN string). */
  readonly policyStoreArn: string;
  /** The Cognito user pool id (Identity) — `GALAXY_AUTH_ISSUER`/`GALAXY_AUTH_JWKS_URL`. */
  readonly userPoolId: string;
  /** The PKCE client id (Identity) — part of `GALAXY_AUTH_AUDIENCE`. */
  readonly webClientClientId: string;
  /**
   * The agent-runtime M2M client id (ComponentIdentities `agentRuntimeClientId`)
   * — joins `GALAXY_AUTH_AUDIENCE` additively (task 6.4, design › Security and
   * IAM › Model-registry call path). The runtime identity resolves profiles and
   * reads bindings only; every registry write is refused 403. Required.
   */
  readonly agentRuntimeClientId: string;
  /** The hub publish-boundary URL (EventHub) — `GALAXY_HUB_PUBLISH_URL` (ADR-0001: the only write path to the bus). */
  readonly hubPublishUrl: string;
  /**
   * The dedicated model-registry M2M publisher client id — **consumed** from
   * the `ComponentIdentities` registry stack (ADR-0004), not provisioned
   * here. `GALAXY_M2M_CLIENT_ID` + the `modelRegistryPublishBinding`
   * interpolation.
   */
  readonly m2mClientId: string;
  /** The client-credentials token endpoint (Identity) — `GALAXY_AUTH_TOKEN_ENDPOINT`. */
  readonly authTokenEndpoint: string;
}

/** The dedicated M2M client secret path (least-privilege `GetSecretValue` scope for the API function). The client itself is provisioned by the ComponentIdentities registry (ADR-0004). */
const M2M_SECRET_NAME = 'galaxy/dev/model-registry/m2m-client-secret';
/** The platform model-secret name prefix (design › §10/§11): a profile's `secretReference` points at a secret whose name starts with it. */
const MODEL_SECRET_PREFIX = 'galaxy-model-';
/** The component's outbox table (design › §11; the sweeper registry in EventHub iterates it). */
const OUTBOX_TABLE = 'model_registry_outbox';
/** The connectivity-probe timeout bound (design › D7; the service clamps at ≤ 10 s). */
const CONNECTIVITY_TEST_TIMEOUT_S = '10';

export class ModelRegistryStack extends cdk.Stack {
  public readonly apiEndpoint: string;

  constructor(scope: Construct, id: string, props: ModelRegistryStackProps) {
    super(scope, id, props);

    // One stack = one component group; the aspect checks this stack-level tag.
    Tags.of(this).add('component', 'model-registry');

    const region = this.region;
    const account = this.account;

    // -------------------------------------------------------- Cedar policy
    // The additive publish binding in the EXISTING policy store (design ›
    // §10; the `GalaxyIdentity::Action` namespace; the `name/`-prefixed VP
    // name per the delivered ICA fix). It pins the model-registry publisher
    // client to `sourceComponent == "model-registry"` (the delivered
    // productOrderingPublishBinding / partyAccountPublishBinding pattern).
    // Without it the hub denies `publishEvent` for this component and the
    // profile/binding event legs fail. The five ACTIONS + the any-authenticated
    // `readModelRegistry` permit live in the Identity stack (task 6.1); the
    // admin mutations ride the delivered `adminFullAccess` blanket.
    //
    // The binding interpolates the CONSUMED ComponentIdentities client-id
    // token (deploy-time token; CloudFormation resolves it at deploy). It
    // lives HERE, not in the Identity stack, because Identity deploys BEFORE
    // ComponentIdentities — a client-id reference there would close a CFN
    // cycle.
    const publishBindingStatement =
      `permit(principal == Client::"${props.m2mClientId}", ` +
      'action == GalaxyIdentity::Action::"publishEvent", resource) ' +
      'when { context.sourceComponent == "model-registry" };';

    new verifiedpermissions.CfnPolicy(this, 'ModelRegistryPublishBinding', {
      policyStoreId: props.policyStoreId,
      // The Verified Permissions API requires the `name/` prefix (ICA fix).
      name: 'name/modelRegistryPublishBinding',
      definition: { static: { statement: publishBindingStatement } },
    });

    // ------------------------------------------------- DSQL migrations (CR)
    // Applies the bundled model-registry migrations (model_registry_profile,
    // model_registry_binding, model_registry_audit + five async indexes, and
    // the model_registry_outbox table derived from py-common's OUTBOX_DDL +
    // its index) — byte-identical copies of `services/model-registry/
    // migrations/` + `services/model-registry/outbox/`, proven by the lambda's
    // parity test. Idempotent (`schema_migrations` ledger). The stack has no
    // seed custom resource of its own.
    const migrationFunction = new GalaxyPythonFunction(this, 'MigrationFunction', {
      component: 'model-registry',
      entry: path.join(__dirname, '..', 'lambda', 'model-registry-migrations'),
      handler: 'galaxy_model_registry_migrations.handler.lambda_handler',
      description: 'Galaxy model-registry DSQL migration custom resource (add-model-registry)',
      timeout: Duration.minutes(5),
      environment: {
        GALAXY_DSQL_HOST: props.dsqlClusterEndpoint,
        GALAXY_DSQL_REGION: region,
        // ICA-12: connects as the `admin` DSQL role (the delivered pattern;
        // a custom role would need a CREATE ROLE bootstrap no stack performs).
        GALAXY_DSQL_USER: 'admin',
      },
      policyStatements: [
        // Migration function: DSQL connect only (design › §10 — no VP, no
        // Secrets Manager, no DynamoDB). The design's grant table scopes this
        // custom resource to `dsql:DbConnectAdmin` (the DDL runs as the `admin`
        // role, ICA-12); DbConnect is NOT granted — least privilege.
        new iam.PolicyStatement({
          actions: ['dsql:DbConnectAdmin'],
          resources: [props.dsqlClusterArn],
        }),
      ],
    });
    const migrationProvider = new cr.Provider(this, 'MigrationProvider', {
      onEventHandler: migrationFunction,
    });
    new cdk.CustomResource(this, 'Migrations', {
      serviceToken: migrationProvider.serviceToken,
      resourceType: 'Custom::GalaxyModelRegistryMigrations',
      // Content trigger (board m-2078): the hash of the bundled migration set
      // (the Lambda's shipped `src/`). CFN re-invokes a custom resource only on
      // a PROPERTY change, never on a Lambda-code-only update, so without this
      // the CR would not re-run when a change bundles new migrations into the
      // existing stack. The handler is idempotent (`schema_migrations` ledger).
      properties: { contentHash: bundledContentHash(migrationFunction.entry) },
    });

    // --------------------------------------------------------- model API
    // The authorizer seam is deliberately UNSET (design › §9/§12: handler-side
    // RS256/JWKS auth via `tmf_handler(auth=AuthConfig(...))`, so the 401 log
    // carries the request's correlation id). The stage throttle is the
    // GalaxyHttpApi default (rateLimit 100 / burstLimit 50).
    const modelApi = new GalaxyHttpApi(this, 'ModelRegistryApi', {
      component: 'model-registry',
      apiName: 'galaxy-dev-model-registry',
      description: 'Galaxy model-registry API (BYO-model profiles, bindings, resolution, audit)',
    });
    this.apiEndpoint = modelApi.api.apiEndpoint;

    // The router Lambda (design › §9 — `model_registry.router.handler`
    // dispatches by path to the per-route tmf_handler handlers; the TMF base
    // path `/tmf-api/modelRegistryManagement/v1`).
    const apiFunction = new GalaxyPythonFunction(this, 'ModelRegistryApiFunction', {
      component: 'model-registry',
      entry: path.join(__dirname, '..', '..', 'services', 'model-registry'),
      handler: 'model_registry.router.handler',
      description: 'Galaxy model-registry handlers (add-model-registry)',
      timeout: Duration.seconds(30),
      environment: {
        GALAXY_DSQL_HOST: props.dsqlClusterEndpoint,
        GALAXY_DSQL_REGION: region,
        GALAXY_DSQL_USER: 'admin',
        GALAXY_VP_POLICY_STORE_ID: props.policyStoreId,
        GALAXY_AUTH_ISSUER: `https://cognito-idp.${region}.amazonaws.com/${props.userPoolId}`,
        GALAXY_AUTH_JWKS_URL: `https://cognito-idp.${region}.amazonaws.com/${props.userPoolId}/.well-known/jwks.json`,
        // Allowed aud/client_id: the PKCE web client id (human users) + the
        // agent-runtime M2M client id (profile/binding reads — additive,
        // task 6.4). The model-registry's OWN M2M publisher client is NOT here
        // — it is the hub-publish identity, not an API caller.
        GALAXY_AUTH_AUDIENCE: `${props.webClientClientId},${props.agentRuntimeClientId}`,
        // The hub publish boundary (ADR-0001): the only write path to the bus.
        GALAXY_HUB_PUBLISH_URL: props.hubPublishUrl,
        // The dedicated M2M publisher client (ADR-0003/0004 — consumed from
        // ComponentIdentities). The client SECRET stays in Secrets Manager
        // (read at run time by m2m.py, never an env var).
        GALAXY_M2M_CLIENT_ID: props.m2mClientId,
        GALAXY_AUTH_TOKEN_ENDPOINT: props.authTokenEndpoint,
        // The component's outbox table (design › §11; the EventHub sweeper
        // registry iterates it — additive entry, task 6.1).
        GALAXY_OUTBOX_TABLE: OUTBOX_TABLE,
        // The platform model-secret ARN prefix (design › §11): scopes the
        // secret-reference validation + the connectivity test (T-1/T-3).
        GALAXY_MODEL_SECRET_PREFIX: `arn:aws:secretsmanager:${region}:${account}:secret:${MODEL_SECRET_PREFIX}`,
        // The connectivity-probe timeout bound (design › D7; the service
        // clamps at ≤ 10 s).
        GALAXY_CONNECTIVITY_TEST_TIMEOUT_S: CONNECTIVITY_TEST_TIMEOUT_S,
        // GALAXY_POLICY_FORCE_FAIL is NEVER set here (test-only toggle).
      },
      policyStatements: [
        // DSQL (design › §10). ICA-12: the `admin` role requires
        // DbConnectAdmin; DbConnect kept as the baseline connect grant.
        new iam.PolicyStatement({
          actions: ['dsql:DbConnect', 'dsql:DbConnectAdmin'],
          resources: [props.dsqlClusterArn],
        }),
        // One fail-closed Cedar decision per gated operation (the five
        // model-registry actions). The resource is the policy store's ACTUAL
        // ARN (passed from the identity stack), not a hand-built string — the
        // VP IAM check uses the store's real ARN.
        new iam.PolicyStatement({
          actions: ['verifiedpermissions:IsAuthorized'],
          resources: [props.policyStoreArn],
        }),
        // Secrets Manager (design › §10, T-3/T-9): DescribeSecret +
        // GetSecretValue scoped to (a) the platform model-secret prefix — the
        // operator-stored model credentials a profile's `secretReference`
        // points at, read ONLY for the connectivity test (D7/R2), never for
        // resolution — and (b) the dedicated M2M client-secret path (the token
        // exchange). NO wildcard secret access; the trailing `*` on each path
        // is the Secrets Manager random-suffix form, confined to these two
        // scopes.
        new iam.PolicyStatement({
          actions: ['secretsmanager:DescribeSecret', 'secretsmanager:GetSecretValue'],
          resources: [
            `arn:aws:secretsmanager:${region}:${account}:secret:${MODEL_SECRET_PREFIX}*`,
            `arn:aws:secretsmanager:${region}:${account}:secret:${M2M_SECRET_NAME}*`,
          ],
        }),
        // NO events:PutEvents grant: publication goes through the hub's HTTP
        // publish boundary (ADR-0001), never direct IAM. NO S3, NO SQS, NO
        // DynamoDB (the idempotency gateway is not on this component's path —
        // design › §11), NO cognito-idp (the token exchange is an HTTPS call to
        // the token endpoint, not an IAM action).
      ],
      // X-Ray traces (design › §10): the AWS-managed X-Ray daemon write policy.
      additionalManagedPolicies: [
        iam.ManagedPolicy.fromAwsManagedPolicyName('AWSXRayDaemonWriteAccess'),
      ],
    });

    // Wire the contract route (contracts/openapi/model-registry.yaml — the TMF
    // base path `/tmf-api/modelRegistryManagement/v1`) to the router Lambda: one
    // root proxy route covering every method + sub-resource (the router
    // dispatches).
    const integration = new HttpLambdaIntegration('ModelRegistryIntegration', apiFunction);
    modelApi.api.addRoutes({
      path: '/{proxy+}',
      methods: [HttpMethod.ANY],
      integration,
    });

    // ---------------------------------------------------------------- outputs
    new CfnOutput(this, 'ApiEndpoint', {
      value: modelApi.api.apiEndpoint,
      description: 'Model-registry HTTP API endpoint',
    });

    // ---------------------------------------------------------- acknowledgments
    // Documented cdk-nag suppressions (written reasons), matching the
    // party-account / product-ordering stacks.

    // APIG4 — the API authenticates in the handler (tmf_handler with
    // auth=AuthConfig(...)), not at the gateway (design › §9/§12). The
    // authorizer seam is deliberately unset; unauthenticated requests reach the
    // Lambda (stage-throttled 100 rps / 50 burst) and are rejected with a TMF
    // 401.
    Validations.of(modelApi).acknowledge({
      id: 'AwsSolutions-APIG4',
      reason:
        'Handler-side JWT auth (tmf_handler auth=AuthConfig) is the decided mechanism ' +
        '(design › §9/§12); the gateway authorizer seam is deliberately unset. ' +
        'Unauthenticated requests are throttled at the stage (rateLimit 100 / burstLimit 50) ' +
        'and rejected with a TMF 401 in application code.',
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
    // statements (design › §10).
    const iam4Reason =
      'The Lambda execution role uses the AWS-managed AWSLambdaBasicExecutionRole policy ' +
      '(CloudWatch Logs write only), the standard minimal Lambda role, plus scoped ' +
      'least-privilege inline statements (design › §10).';
    // IAM5 — the API role's secret grants use a trailing wildcard (Secrets
    // Manager ARNs carry a random suffix), confined to the model-secret prefix
    // and the M2M client-secret path (design › §10).
    const iam5Reason =
      'Secrets Manager appends a random suffix to secret ARNs, so the secret-path grants ' +
      'use a trailing wildcard; the wildcard is confined to the galaxy-model- model-secret ' +
      'prefix and the galaxy/dev/model-registry M2M client-secret path (design › §10).';

    for (const fn of [migrationFunction, apiFunction]) {
      Validations.of(fn).acknowledge({ id: 'AwsSolutions-L1', reason: l1Reason });
      if (fn.role) {
        Validations.of(fn.role).acknowledge({ id: 'AwsSolutions-IAM4', reason: iam4Reason });
      }
    }
    // IAM5 only where a wildcard grant exists (the API role's secret grants).
    if (apiFunction.role) {
      Validations.of(apiFunction.role).acknowledge({ id: 'AwsSolutions-IAM5', reason: iam5Reason });
    }

    // The CDK custom-resources Provider framework Lambda + ServiceRole are
    // aws-cdk-lib internals Galaxy does not control.
    const frameworkReason =
      'CDK custom-resources Provider framework internal (aws-cdk-lib): the framework ' +
      'Lambda runtime, its AWS-managed ServiceRole policy, and its invoke/CloudFormation-' +
      'response policy are set by aws-cdk-lib, not by Galaxy.';
    Validations.of(migrationProvider).acknowledge({ id: 'AwsSolutions-L1', reason: frameworkReason });
    Validations.of(migrationProvider).acknowledge({ id: 'AwsSolutions-IAM4', reason: frameworkReason });
    Validations.of(migrationProvider).acknowledge({ id: 'AwsSolutions-IAM5', reason: frameworkReason });
  }
}