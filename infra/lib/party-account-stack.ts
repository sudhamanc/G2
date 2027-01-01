import * as path from 'node:path';
import * as cdk from 'aws-cdk-lib';
import * as iam from 'aws-cdk-lib/aws-iam';
import * as lambda from 'aws-cdk-lib/aws-lambda';
import * as sqs from 'aws-cdk-lib/aws-sqs';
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
import type { Construct } from 'constructs';

/**
 * The party-account stack (add-party-account task 8.3; design › §9 —
 * `Galaxy-dev-PartyAccount`): the customer/party/billing-account reference
 * registry. Three `GalaxyPythonFunction`s — the API router (handler-side
 * auth, D1), the SQS consumer (the async channel runs the SAME idempotent
 * handlers) and the plain scheduled-sync entry — behind one HTTP API
 * (authorizer seam **unset**, route `ANY /{proxy+}`), the commands queue +
 * DLQ, the EventBridge Scheduler sweep schedule, the DSQL-migration custom
 * resource, and the additive Cedar policies in the **existing** Verified
 * Permissions store (the five named policies of design › §6 PLUS the
 * publish binding of D9 — see the note below).
 *
 * Deploy order: Foundation → Identity → ComponentIdentities → EventHub →
 * PartySimulator → **PartyAccount**. The M2M publisher client is CONSUMED
 * from ComponentIdentities (ADR-0004), never provisioned here; the source-
 * of-truth base URL is the PartySimulator API endpoint (D10 — swapping the
 * simulator for a live system is a config change, no deploy).
 *
 * **TM-PA-03 (consumer idempotency):** the consumer function RETAINS
 * `IDEMPOTENCY_TABLE_NAME` and the five idempotency verbs — the shared
 * idempotent handlers run the delivered `IdempotencyGateway` on the queue
 * path too, so a replayed/DLQ-redriven message cannot duplicate a side
 * effect. Its env drops ONLY the JWT/Cedar vars (the queue path has no
 * JWT/Cedar step — the queue policy is the authorization boundary, T-12).
 *
 * **TM-PA-01 (named-Client permit):** `name/partyResolveReferenceClient`
 * pins the product-ordering M2M client id (`principal == Client::<id>`) —
 * never a blanket `principal is Client` grant; `adminFullAccess` requires
 * `principal is User` and does not cover M2M.
 *
 * **lld-2 (add-project-management-core, design D12):**
 * `name/projectManagementResolveReferenceClient` is the SECOND named-Client
 * readPartyData permit — it pins the project-management M2M client id, whose
 * event-fed consumer resolves the order's customer via
 * `resolveReferenceByExternalId` with its OWN M2M token. Additive: one new
 * client gains the action the delivered pattern already defines; no existing
 * grant is broadened.
 *
 * **T-12 (queue trust):** the commands queue is IAM-only — `SendMessage` is
 * granted ONLY from scoped grants (never wildcarded). No in-stack sender
 * exists today (the product-ordering / order-operations backends land the
 * grants when they arrive); the queue policy carries the SSL-only deny and
 * the consumer's scoped consume grants.
 *
 * **Publish binding (D9):** design › §9's construct table enumerates five
 * `CfnPolicy`s, but D9 / §10 / the HLD component view require the
 * `sourceComponent == "party-account"` publish binding — without it the hub
 * denies `publishEvent` for this component's publisher and the party-role
 * event leg fails. This stack therefore ships SEVEN delivered policies: the
 * five named ones, the lld-2 `name/projectManagementResolveReferenceClient`
 * named-Client permit plus `name/partyAccountPublishBinding` (the delivered
 * productOrderingPublishBinding pattern). Flagged on the board for
 * technical-designer.
 *
 * **add-user-groups task 5.5 (m-5097):** two additive `programManager`
 * `readPartyData` permits (`name/partyReadCollectionProgramManager`,
 * `name/partyReadAssignedRecordProgramManager`) so a program-manager-only
 * caller can read collections and records inside its supervised/group-covered
 * union (`context.assignedCustomers`). Same statement shape as the delivered
 * PM permits (resource variable + bare type name in `when`, `principal is
 * User`, no `context has` guard); the seven delivered statements are
 * byte-identical; no new action, resource type, schema entry, IAM grant, env
 * var or AWS resource.
 */
export interface PartyAccountStackProps extends cdk.StackProps {
  /** DSQL cluster endpoint (Foundation) — `GALAXY_DSQL_HOST`. */
  readonly dsqlClusterEndpoint: string;
  /** DSQL cluster ARN (Foundation) — for the `dsql:DbConnect`/`DbConnectAdmin` grants. */
  readonly dsqlClusterArn: string;
  /** Shared idempotency table name (Foundation) — `IDEMPOTENCY_TABLE_NAME` (API + consumer functions, TM-PA-03). */
  readonly idempotencyTableName: string;
  /** The EXISTING Verified Permissions policy store id (Identity) — the stack's Cedar policies are added to it, additively (design › §6). */
  readonly policyStoreId: string;
  /** The policy store's ARN (Identity) — the API role's `verifiedpermissions:IsAuthorized` grant targets THIS ARN (never a hand-built ARN string). */
  readonly policyStoreArn: string;
  /** The Cognito user pool id (Identity) — `GALAXY_AUTH_ISSUER`/`GALAXY_AUTH_JWKS_URL`. */
  readonly userPoolId: string;
  /** The Cognito user pool ARN (Identity) — design › §9 props parity (reserved; no grant needs it today). */
  readonly userPoolArn: string;
  /** The PKCE client id (Identity) — part of `GALAXY_AUTH_AUDIENCE`. */
  readonly webClientClientId: string;
  /** The hub publish-boundary URL (EventHub) — `GALAXY_HUB_PUBLISH_URL` (ADR-0001: the only write path to the bus). */
  readonly hubPublishUrl: string;
  /**
   * The dedicated party-account M2M publisher client id — **consumed** from
   * the `ComponentIdentities` registry stack (ADR-0004/D9), not provisioned
   * here. `GALAXY_M2M_CLIENT_ID` + the `partyAccountPublishBinding`
   * interpolation.
   */
  readonly m2mClientId: string;
  /**
   * The product-ordering M2M client id (ComponentIdentities) — the
   * named-Client pin for `readPartyData` (`name/partyResolveReferenceClient`,
   * §6/TM-PA-01) and part of `GALAXY_AUTH_AUDIENCE` (its tokens are accepted
   * on the resolution surface).
   */
  readonly productOrderingM2mClientId: string;
  /**
   * The project-management M2M client id (ComponentIdentities) — the SECOND
   * named-Client pin for `readPartyData`
   * (`name/projectManagementResolveReferenceClient`, add-project-management-core
   * lld-2 / design D12): the event-fed consumer resolves the order's customer
   * via `resolveReferenceByExternalId` with its OWN M2M token, so without this
   * permit every order dead-letters on a Cedar deny. Also part of
   * `GALAXY_AUTH_AUDIENCE` (its tokens are accepted on the resolution
   * surface — same treatment as the product-ordering client).
   */
  readonly projectManagementM2mClientId: string;
  /** The client-credentials token endpoint (Identity) — `GALAXY_AUTH_TOKEN_ENDPOINT`. */
  readonly authTokenEndpoint: string;
  /**
   * The party simulator API endpoint (PartySimulator output) —
   * `PARTY_SYSTEM_BASE_URL` (D10: the source-of-truth base URL the sync
   * pulls from; fixed — no SSRF surface; swapping the simulator for a live
   * system is a config change).
   */
  readonly partySimulatorApiUrl: string;
  /**
   * The scheduled sweep interval (HLD: interval = deployment configuration).
   * Default 5 minutes.
   */
  readonly sweepInterval?: Duration;
}

/** The dedicated M2M client secret path (least-privilege `GetSecretValue` scope for API + consumer + sync). The client itself is provisioned by the ComponentIdentities registry (ADR-0004). */
const M2M_SECRET_NAME = 'galaxy/dev/party-account/m2m-client-secret';
/** The async commands queue + DLQ naming (design › §9). */
const COMMANDS_QUEUE_NAME = 'galaxy-dev-party-account-commands';

export class PartyAccountStack extends cdk.Stack {
  /** The party-account HTTP API endpoint (the ApiEndpoint output; consumed
   * cross-stack by Galaxy-dev-ProjectManagement's PARTY_ACCOUNT_BASE_URL —
   * add-project-management-core D12 customer-reference resolution). */
  public readonly apiEndpoint: string;

  constructor(scope: Construct, id: string, props: PartyAccountStackProps) {
    super(scope, id, props);

    // One stack = one component group; the aspect checks this stack-level tag.
    Tags.of(this).add('component', 'party-account');

    const region = this.region;
    const account = this.account;

    // -------------------------------------------------------- Cedar policies
    // Additive policies in the EXISTING policy store (design › §6; the
    // `GalaxyIdentity::Action` namespace; `name/`-prefixed VP names per the
    // delivered ICA fix). All interpolate the CONSUMED ComponentIdentities
    // client-id tokens (deploy-time tokens; CloudFormation resolves them at
    // deploy — the delivered orderIntakeProductOrder precedent).
    //
    // BUILD-STAGE CEDAR VERIFICATION (the m-0015 lesson — task 9.2, real
    // Cedar): an assigned PM is allowed; an unassigned PM is denied 403; a
    // non-order-operations caller recording an interaction is denied; a
    // non-admin triggering a sync is denied; the product-ordering M2M client
    // is allowed on resolveReferenceByExternalId; ANY OTHER Client principal
    // is denied (the named-Client permit, TM-PA-01).
    // DEPLOY FIX (add-party-account 11.1): the resource slot must be the
    // `resource` variable — a bare type name there (`GalaxyIdentity::PartyCollection`)
    // is rejected by the VP API ("Failed to validate policy body", verified
    // against the live store 2026-12-08). The type constraint moves into the
    // `when` clause (`resource is <Type>`), which is semantically identical
    // and accepted by the VP API.
    // DEPLOY FIX 2 (same day): VP matches the request's `entityType` string
    // LITERALLY against the policy's `is` check. The delivered py-common
    // `authorize()` sends BARE entityTypes (`PartyCollection`/`PartyRecord` —
    // the shared convention across all components; a bare `User` principal
    // matches `principal is User` the same way). A fully-qualified
    // `resource is GalaxyIdentity::PartyCollection` therefore NEVER matches
    // the request and every PM collection read denied 403 (reproduced with
    // IsAuthorized against the live store; bare form → ALLOW). The `is`
    // checks below use the bare type names to match the wire convention.
    const readCollectionStatement =
      'permit(principal, action == GalaxyIdentity::Action::"readPartyData", resource) ' +
      'when { principal is User && resource is PartyCollection ' +
      '&& principal.roles.contains("customerProjectManager") };';

    const readAssignedRecordStatement =
      'permit(principal, action == GalaxyIdentity::Action::"readPartyData", resource) ' +
      'when { principal is User && resource is PartyRecord ' +
      '&& principal.roles.contains("customerProjectManager") ' +
      '&& context.assignedCustomers.contains(context.targetCustomer) };';

    // add-user-groups task 5.5 (m-5097): the two additive `programManager`
    // `readPartyData` permits. Same delivered shape as the PM permits above —
    // only the role predicate differs (`programManager` instead of
    // `customerProjectManager`). Both require `principal is User`; no Client is
    // granted (the named-Client pins above stay unchanged). No `context has`
    // guard: the policy helper always passes `assignedCustomers` and passes
    // `targetCustomer` on every `PartyRecord` decision.
    const readCollectionProgramManagerStatement =
      'permit(principal, action == GalaxyIdentity::Action::"readPartyData", resource) ' +
      'when { principal is User && resource is PartyCollection ' +
      '&& principal.roles.contains("programManager") };';

    const readAssignedRecordProgramManagerStatement =
      'permit(principal, action == GalaxyIdentity::Action::"readPartyData", resource) ' +
      'when { principal is User && resource is PartyRecord ' +
      '&& principal.roles.contains("programManager") ' +
      '&& context.assignedCustomers.contains(context.targetCustomer) };';

    const recordInteractionStatement =
      'permit(principal, action == GalaxyIdentity::Action::"recordPartyInteraction", resource) ' +
      'when { principal is User && principal.roles.contains("orderOperations") };';

    const triggerSyncStatement =
      'permit(principal, action == GalaxyIdentity::Action::"triggerReferenceSync", resource) ' +
      'when { principal is User && principal.roles.contains("admin") };';

    // TM-PA-01: the named-Client permit — pins the product-ordering M2M
    // client id; NEVER a blanket `principal is Client` grant.
    const resolveReferenceClientStatement =
      `permit(principal == Client::"${props.productOrderingM2mClientId}", ` +
      'action == GalaxyIdentity::Action::"readPartyData", resource);';

    // add-project-management-core (lld-2; design D12): the SECOND named-Client
    // permit — pins the project-management M2M client id for readPartyData
    // (the event-fed consumer resolves the order's customer via
    // resolveReferenceByExternalId with its OWN M2M token). Same shape as the
    // product-ordering pin above: `principal == Client::<id>`, readPartyData
    // only, NEVER a blanket `principal is Client` grant. Additive — it grants
    // one new client the action the delivered pattern already defines; no
    // existing grant is broadened.
    const projectManagementResolveReferenceClientStatement =
      `permit(principal == Client::"${props.projectManagementM2mClientId}", ` +
      'action == GalaxyIdentity::Action::"readPartyData", resource);';

    // D9: the publish binding — pins the party-account publisher client to
    // `sourceComponent == "party-account"` (the delivered
    // productOrderingPublishBinding pattern). Without it the hub denies
    // `publishEvent` for this component and the party-role event leg fails.
    const publishBindingStatement =
      `permit(principal == Client::"${props.m2mClientId}", ` +
      'action == GalaxyIdentity::Action::"publishEvent", resource) ' +
      'when { context.sourceComponent == "party-account" };';

    const cedarPolicies: Record<string, string> = {
      PartyReadCollection: readCollectionStatement,
      PartyReadAssignedRecord: readAssignedRecordStatement,
      PartyRecordInteraction: recordInteractionStatement,
      PartyTriggerReferenceSync: triggerSyncStatement,
      PartyResolveReferenceClient: resolveReferenceClientStatement,
      // add-project-management-core (lld-2; design D12): the project-management
      // named-Client readPartyData pin (the event-fed consumer resolves the
      // order's customer with its own M2M token).
      ProjectManagementResolveReferenceClient: projectManagementResolveReferenceClientStatement,
      PartyAccountPublishBinding: publishBindingStatement,
      // add-user-groups task 5.5 (m-5097): additive programManager readPartyData
      // permits (collections + assigned/covered records).
      PartyReadCollectionProgramManager: readCollectionProgramManagerStatement,
      PartyReadAssignedRecordProgramManager: readAssignedRecordProgramManagerStatement,
    };
    for (const [name, statement] of Object.entries(cedarPolicies)) {
      new verifiedpermissions.CfnPolicy(this, name, {
        policyStoreId: props.policyStoreId,
        // The Verified Permissions API requires the `name/` prefix (ICA fix).
        name: `name/${name.charAt(0).toLowerCase()}${name.slice(1)}`,
        definition: { static: { statement } },
      });
    }

    // ------------------------------------------------- DSQL migrations (CR)
    // Applies the bundled party-account migrations (party_customer,
    // party_role, party_account, party_interaction, party_sync_run + eight
    // async indexes, and the party_account_outbox table derived from
    // py-common's OUTBOX_DDL) — byte-identical copies of
    // `services/party-account/migrations/` + `services/party-account/outbox/`,
    // proven by the lambda's parity test. Idempotent (`schema_migrations`
    // ledger). The stack has no seed custom resource of its own (the
    // `orderOperations` role row is seeded by the Identity stack).
    const migrationFunction = new GalaxyPythonFunction(this, 'MigrationFunction', {
      component: 'party-account',
      entry: path.join(__dirname, '..', 'lambda', 'party-account-migrations'),
      handler: 'galaxy_party_account_migrations.handler.lambda_handler',
      description: 'Galaxy party-account DSQL migration custom resource (add-party-account)',
      timeout: Duration.minutes(5),
      environment: {
        GALAXY_DSQL_HOST: props.dsqlClusterEndpoint,
        GALAXY_DSQL_REGION: region,
        // ICA-12: connects as the `admin` DSQL role (the delivered pattern;
        // a custom role would need a CREATE ROLE bootstrap no stack performs).
        GALAXY_DSQL_USER: 'admin',
      },
      policyStatements: [
        // Migration function: DSQL connect only (design › §9 — no SQS, no VP,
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
    new cdk.CustomResource(this, 'Migrations', {
      serviceToken: migrationProvider.serviceToken,
      resourceType: 'Custom::GalaxyPartyAccountMigrations',
      // Content trigger (board m-2078): the hash of the bundled migration set
      // (the Lambda's shipped `src/`). CFN re-invokes a custom resource only on
      // a PROPERTY change, never on a Lambda-code-only update, so without this
      // the CR would not re-run when a change bundles new migrations into the
      // existing stack. The handler is idempotent (`schema_migrations` ledger).
      properties: { contentHash: bundledContentHash(migrationFunction.entry) },
    });

    // --------------------------------------------------------- party API (D1)
    // The authorizer seam is deliberately UNSET (design › D1: handler-side
    // RS256/JWKS auth via `tmf_handler(auth=AuthConfig(...))`, so the 401 log
    // carries the request's correlation id). The stage throttle is the
    // GalaxyHttpApi default (rateLimit 100 / burstLimit 50 — T-10).
    const partyApi = new GalaxyHttpApi(this, 'PartyAccountApi', {
      component: 'party-account',
      apiName: 'galaxy-dev-party-account',
      description: 'Galaxy party-account API (TMF629/632/666 references + Galaxy extensions)',
    });

    // The router Lambda (design › §7 — `party_account.router.handler`
    // dispatches by path to the per-route tmf_handler handlers; the three TMF
    // base paths + the marked Galaxy extension base path).
    const apiFunction = new GalaxyPythonFunction(this, 'PartyAccountApiFunction', {
      component: 'party-account',
      entry: path.join(__dirname, '..', '..', 'services', 'party-account'),
      handler: 'party_account.router.handler',
      description: 'Galaxy party-account handlers (add-party-account)',
      timeout: Duration.seconds(30),
      environment: {
        GALAXY_DSQL_HOST: props.dsqlClusterEndpoint,
        GALAXY_DSQL_REGION: region,
        GALAXY_DSQL_USER: 'admin',
        GALAXY_VP_POLICY_STORE_ID: props.policyStoreId,
        GALAXY_AUTH_ISSUER: `https://cognito-idp.${region}.amazonaws.com/${props.userPoolId}`,
        GALAXY_AUTH_JWKS_URL: `https://cognito-idp.${region}.amazonaws.com/${props.userPoolId}/.well-known/jwks.json`,
        // Allowed aud/client_id: the PKCE web client id (human users) + the
        // product-ordering M2M client id (the named-Client resolution caller,
        // TM-PA-01 — its tokens must pass audience validation before the
        // per-item readPartyData decision) AND the project-management M2M
        // client id (add-project-management-core lld-2 / design D12 — the
        // event-fed consumer resolves the order's customer with its OWN M2M
        // token on the same resolution surface).
        GALAXY_AUTH_AUDIENCE: `${props.webClientClientId},${props.productOrderingM2mClientId},${props.projectManagementM2mClientId}`,
        // TM-PA-03: the shared idempotent handlers run the delivered
        // IdempotencyGateway on BOTH the REST and the queue path.
        IDEMPOTENCY_TABLE_NAME: props.idempotencyTableName,
        // The hub publish boundary (ADR-0001): the only write path to the bus.
        GALAXY_HUB_PUBLISH_URL: props.hubPublishUrl,
        // The source-of-truth base URL (fixed — no SSRF surface; D10). The
        // sync client appends the simulator's data paths.
        PARTY_SYSTEM_BASE_URL: props.partySimulatorApiUrl,
        // The dedicated M2M publisher client (ADR-0003/0004/D9 — consumed
        // from ComponentIdentities). The client SECRET stays in Secrets
        // Manager (read at run time by m2m.py, never an env var).
        GALAXY_M2M_CLIENT_ID: props.m2mClientId,
        GALAXY_AUTH_TOKEN_ENDPOINT: props.authTokenEndpoint,
        // GALAXY_POLICY_FORCE_FAIL is NEVER set here (test-only toggle).
      },
      policyStatements: [
        // DSQL (design › §9). ICA-12: the `admin` role requires
        // DbConnectAdmin; DbConnect kept as the baseline connect grant.
        new iam.PolicyStatement({
          actions: ['dsql:DbConnect', 'dsql:DbConnectAdmin'],
          resources: [props.dsqlClusterArn],
        }),
        // One fail-closed Cedar decision per gated operation (readPartyData /
        // recordPartyInteraction / triggerReferenceSync). The resource is the
        // policy store's ACTUAL ARN (passed from the identity stack), not a
        // hand-built string — the VP IAM check uses the store's real ARN.
        new iam.PolicyStatement({
          actions: ['verifiedpermissions:IsAuthorized'],
          resources: [props.policyStoreArn],
        }),
        // Powertools idempotency: ALL FIVE verbs (the m-0015 lesson — a
        // missing verb 500s with AccessDenied at deploy smoke). GetItem read,
        // PutItem in-progress, UpdateItem success/failure, ConditionCheckItem
        // conditional writes, DeleteItem cleanup.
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
        // API, consumer AND sync — design › §10). The wildcard is confined to
        // the party-account secret path (Secrets Manager ARNs carry a random
        // suffix).
        new iam.PolicyStatement({
          actions: ['secretsmanager:GetSecretValue'],
          resources: [
            `arn:aws:secretsmanager:${region}:${account}:secret:${M2M_SECRET_NAME}*`,
          ],
        }),
        // NO SQS grant (design › §9 — the API function never touches the
        // queue) and NO events:PutEvents grant: publication goes through the
        // hub's HTTP publish boundary (ADR-0001), never direct IAM.
      ],
    });

    // Wire the contract route (contracts/openapi/party-account.yaml — the
    // three TMF base paths + the marked Galaxy extension base path) to the
    // router Lambda: one root proxy route covering every method +
    // sub-resource (the router dispatches).
    const integration = new HttpLambdaIntegration('PartyAccountIntegration', apiFunction);
    partyApi.api.addRoutes({
      path: '/{proxy+}',
      methods: [HttpMethod.ANY],
      integration,
    });

    // --------------------------------------------- commands queue + DLQ + ESM (§9)
    // The async channel: a standard SQS queue (+ DLQ, maxReceiveCount 5 —
    // AGENTS.md §2.4) and the consumer Lambda (SQS event source) running the
    // SAME idempotent command handlers as the sync REST entries (design › §5).
    const commandsDlq = new sqs.Queue(this, 'CommandsDlq', {
      queueName: `${COMMANDS_QUEUE_NAME}-dlq`,
      retentionPeriod: Duration.days(14),
    });
    const commandsQueue = new sqs.Queue(this, 'CommandsQueue', {
      queueName: COMMANDS_QUEUE_NAME,
      retentionPeriod: Duration.days(4),
      // The ESM's visibility timeout must exceed the worst-case batch
      // invocation: batch 10 × the consumer's 60 s timeout = 600 s ceiling;
      // 300 s covers the realistic case (the shared handlers are bounded) and
      // a redelivered in-flight message is safe — the IdempotencyGateway is
      // the complete redelivery guard (TM-PA-03).
      visibilityTimeout: Duration.seconds(300),
      deadLetterQueue: { queue: commandsDlq, maxReceiveCount: 5 },
    });

    // SSL-only enforcement (AwsSolutions-SQS4): deny any non-TLS request.
    commandsQueue.addToResourcePolicy(
      new iam.PolicyStatement({
        effect: iam.Effect.DENY,
        principals: [new iam.AnyPrincipal()],
        actions: ['sqs:*'],
        resources: [commandsQueue.queueArn],
        conditions: { Bool: { 'aws:SecureTransport': 'false' } },
      }),
    );

    // T-12 (queue trust): NO `sqs:SendMessage` grant is made here — the
    // queue is IAM-only and SendMessage is granted ONLY from scoped grants
    // (never wildcarded). No in-stack sender exists today: the
    // product-ordering / order-operations backends add their scoped grants
    // when they land (design › §9); the deploy/test tooling uses the
    // deployer's credentials. The queue policy (above) is the authorization
    // boundary for the async entry.

    // The consumer Lambda (design › §9 — `party_account.consumer.handler`,
    // the SQS event-source entry). Env: the API function's env MINUS ONLY
    // the JWT/Cedar vars — it RETAINS IDEMPOTENCY_TABLE_NAME (TM-PA-03: the
    // shared idempotent handlers run the delivered IdempotencyGateway on the
    // queue path too, so the gateway table is required) and retains
    // GALAXY_M2M_CLIENT_ID, GALAXY_AUTH_TOKEN_ENDPOINT, GALAXY_HUB_PUBLISH_URL
    // and PARTY_SYSTEM_BASE_URL (the shared handlers read the M2M secret for
    // post-commit hub publish and the source URL on the queue path). No
    // JWT/Cedar step on the queue path — the queue policy is the
    // authorization boundary (T-12).
    const consumerFunction = new GalaxyPythonFunction(this, 'PartyAccountConsumerFunction', {
      component: 'party-account',
      entry: path.join(__dirname, '..', '..', 'services', 'party-account'),
      handler: 'party_account.consumer.handler',
      description: 'Galaxy party-account async consumer (add-party-account)',
      // Batch 10 × per-message work (source reads bounded, DSQL
      // transactions): 60 s gives the batch headroom inside one invocation.
      timeout: Duration.seconds(60),
      environment: {
        GALAXY_DSQL_HOST: props.dsqlClusterEndpoint,
        GALAXY_DSQL_REGION: region,
        GALAXY_DSQL_USER: 'admin',
        // RETAINED (TM-PA-03): the shared idempotent handlers run the
        // delivered IdempotencyGateway on the queue path too.
        IDEMPOTENCY_TABLE_NAME: props.idempotencyTableName,
        // RETAINED: the shared handlers read the M2M secret for post-commit
        // hub publish and the source URL on the queue path.
        GALAXY_HUB_PUBLISH_URL: props.hubPublishUrl,
        PARTY_SYSTEM_BASE_URL: props.partySimulatorApiUrl,
        GALAXY_M2M_CLIENT_ID: props.m2mClientId,
        GALAXY_AUTH_TOKEN_ENDPOINT: props.authTokenEndpoint,
        // DROPPED (the queue path has no JWT/Cedar step):
        // GALAXY_AUTH_ISSUER, GALAXY_AUTH_JWKS_URL, GALAXY_AUTH_AUDIENCE,
        // GALAXY_VP_POLICY_STORE_ID.
        // GALAXY_POLICY_FORCE_FAIL is NEVER set here (test-only toggle).
      },
      policyStatements: [
        // DSQL: the same cluster grants as the API function (the consumer
        // runs the same command handlers — design › §9).
        new iam.PolicyStatement({
          actions: ['dsql:DbConnect', 'dsql:DbConnectAdmin'],
          resources: [props.dsqlClusterArn],
        }),
        // TM-PA-03: ALL FIVE idempotency verbs on the shared table — the
        // shared IdempotencyGateway runs on the queue path, so the consumer
        // needs the same five verbs as the API function (a replayed/DLQ-
        // redriven message cannot duplicate a side effect).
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
        // The dedicated M2M client secret — the SAME scoped grant as the API
        // function (design › §10: read at run time by m2m.py from API,
        // consumer AND sync).
        new iam.PolicyStatement({
          actions: ['secretsmanager:GetSecretValue'],
          resources: [
            `arn:aws:secretsmanager:${region}:${account}:secret:${M2M_SECRET_NAME}*`,
          ],
        }),
        // NO VP (no Cedar step on the queue path — T-12), NO JWT
        // verification. SQS consume is granted below via
        // grantConsumeMessages (queue + DLQ).
      ],
    });

    // The consumer's ESM grants: ReceiveMessage/DeleteMessage on the commands
    // queue + DLQ ONLY (design › §9). grantConsumeMessages grants exactly
    // those two verbs per queue.
    commandsQueue.grantConsumeMessages(consumerFunction);
    commandsDlq.grantConsumeMessages(consumerFunction);

    // The event source mapping (design › §9: batch size 10,
    // ReportBatchItemFailures — one bad message must not redeliver the whole
    // batch).
    new lambda.EventSourceMapping(this, 'PartyAccountConsumerEsm', {
      eventSourceArn: commandsQueue.queueArn,
      target: consumerFunction,
      batchSize: 10,
      reportBatchItemFailures: true,
    });

    // --------------------------------------------- scheduled sweep (D3, §9)
    // The sync entry: a PLAIN Lambda (no tmf_handler, no HTTP surface — the
    // event-hub sweeper pattern), invoked by EventBridge Scheduler at the
    // deployment-configured interval (HLD: interval = deployment
    // configuration). Env: the API function's env MINUS the JWT/Cedar vars
    // (the scheduled sweep is not a user request).
    const syncFunction = new GalaxyPythonFunction(this, 'PartyAccountSyncFunction', {
      component: 'party-account',
      entry: path.join(__dirname, '..', '..', 'services', 'party-account'),
      handler: 'party_account.sync_entry.handler',
      description: 'Galaxy party-account scheduled sync entry (add-party-account)',
      // The sweep pulls all three listings and upserts in batches of ≤100
      // (one DSQL transaction per batch): 120 s covers demo-scale volumes.
      timeout: Duration.seconds(120),
      environment: {
        GALAXY_DSQL_HOST: props.dsqlClusterEndpoint,
        GALAXY_DSQL_REGION: region,
        GALAXY_DSQL_USER: 'admin',
        // Per design › §9 the sync env is the API env minus the JWT/Cedar
        // vars; IDEMPOTENCY_TABLE_NAME is retained as inert configuration —
        // the sync routine writes no Idempotency-Key-gated command (the
        // IAM grant below carries NO DynamoDB verbs, design › §9).
        IDEMPOTENCY_TABLE_NAME: props.idempotencyTableName,
        GALAXY_HUB_PUBLISH_URL: props.hubPublishUrl,
        PARTY_SYSTEM_BASE_URL: props.partySimulatorApiUrl,
        GALAXY_M2M_CLIENT_ID: props.m2mClientId,
        GALAXY_AUTH_TOKEN_ENDPOINT: props.authTokenEndpoint,
        // DROPPED (the scheduled sweep is not a user request):
        // GALAXY_AUTH_ISSUER, GALAXY_AUTH_JWKS_URL, GALAXY_AUTH_AUDIENCE,
        // GALAXY_VP_POLICY_STORE_ID.
        // GALAXY_POLICY_FORCE_FAIL is NEVER set here (test-only toggle).
      },
      policyStatements: [
        // DSQL: the same cluster grants as the API function (design › §9).
        new iam.PolicyStatement({
          actions: ['dsql:DbConnect', 'dsql:DbConnectAdmin'],
          resources: [props.dsqlClusterArn],
        }),
        // The dedicated M2M client secret — the SAME scoped grant (the sweep
        // publishes party-role events through the hub boundary, design › §10).
        new iam.PolicyStatement({
          actions: ['secretsmanager:GetSecretValue'],
          resources: [
            `arn:aws:secretsmanager:${region}:${account}:secret:${M2M_SECRET_NAME}*`,
          ],
        }),
        // NO VP, NO DynamoDB, NO JWT (design › §9). Egress to the
        // party-simulator URL and the hub publish URL is implicit (no VPC —
        // the Lambda reaches both over the public internet).
      ],
    });

    const syncTarget = new LambdaInvoke(syncFunction);
    new scheduler.Schedule(this, 'SweepSchedule', {
      schedule: scheduler.ScheduleExpression.rate(props.sweepInterval ?? Duration.minutes(5)),
      target: syncTarget,
    });
    // The LambdaInvoke target creates a schedule-invocation role on the stack
    // (`SchedulerRoleForTarget-<hash>`) granting `lambda:InvokeFunction` on
    // the function ARN with a version/alias suffix (`:<name>:*`). The
    // trailing `:*` is how EventBridge Scheduler targets a function
    // version/alias — it is not an over-broad grant — so acknowledge the
    // IAM5 wildcard here (the event-hub sweeper pattern).
    for (const child of this.node.children) {
      const leaf = child.node.path.split('/').pop() ?? '';
      if (leaf.startsWith('SchedulerRoleForTarget')) {
        Validations.of(child).acknowledge({
          id: 'AwsSolutions-IAM5',
          reason:
            'EventBridge Scheduler invokes the sync function via lambda:InvokeFunction on ' +
            'the function ARN with the version/alias suffix (:<name>:*); the trailing ' +
            'wildcard is how Scheduler targets a function version, not an over-broad grant ' +
            '(aws-cdk-lib aws-scheduler-targets LambdaInvoke internal role).',
        });
      }
    }

    // ---------------------------------------------------------------- outputs
    this.apiEndpoint = partyApi.api.apiEndpoint;
    new CfnOutput(this, 'ApiEndpoint', {
      value: partyApi.api.apiEndpoint,
      description: 'Party-account HTTP API endpoint',
    });
    new CfnOutput(this, 'CommandsQueueUrl', {
      value: commandsQueue.queueUrl,
      description: 'Party-account async commands queue URL',
    });
    new CfnOutput(this, 'CommandsQueueArn', {
      value: commandsQueue.queueArn,
      description: 'Party-account async commands queue ARN',
    });

    // ---------------------------------------------------------- acknowledgments
    // Documented cdk-nag suppressions (written reasons), matching the
    // product-ordering / event-hub stacks.

    // APIG4 — the API authenticates in the handler (tmf_handler with
    // auth=AuthConfig(...)), not at the gateway (design › D1). The authorizer
    // seam is deliberately unset; unauthenticated requests reach the Lambda
    // (stage-throttled 100 rps / 50 burst, T-10) and are rejected with a TMF
    // 401.
    Validations.of(partyApi).acknowledge({
      id: 'AwsSolutions-APIG4',
      reason:
        'Handler-side JWT auth (tmf_handler auth=AuthConfig) is the decided mechanism ' +
        '(design › D1); the gateway authorizer seam is deliberately unset. ' +
        'Unauthenticated requests are throttled at the stage (rateLimit 100 / burstLimit 50, ' +
        'T-10) and rejected with a TMF 401 in application code.',
    });

    // SQS4 — the DLQ is internal: only SQS's own redrive writes to it and only
    // the consumer's ESM reads from it; there is no external principal.
    // SSL-only enforcement is applied to the commands queue (the surface
    // senders write to).
    Validations.of(commandsDlq).acknowledge({
      id: 'AwsSolutions-SQS4',
      reason:
        'The DLQ is internal (only SQS redrive writes to it; no external principal can ' +
        'reach it); SSL-only enforcement (aws:SecureTransport) is applied to the commands ' +
        'queue, the surface senders write to (design › §9).',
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
    // statements (design › §9).
    const iam4Reason =
      'The Lambda execution role uses the AWS-managed AWSLambdaBasicExecutionRole policy ' +
      '(CloudWatch Logs write only), the standard minimal Lambda role, plus scoped ' +
      'least-privilege inline statements (design › §9).';
    // IAM5 — the API + consumer + sync roles' secret grants use a trailing
    // wildcard (Secrets Manager ARNs carry a random suffix), confined to the
    // party-account secret path (design › §10).
    const iam5Reason =
      'Secrets Manager appends a random suffix to secret ARNs, so the secret-path grants ' +
      'use a trailing wildcard; the wildcard is confined to the galaxy/dev/party-account ' +
      'secret path (design › §9/§10).';

    for (const fn of [migrationFunction, apiFunction, consumerFunction, syncFunction]) {
      Validations.of(fn).acknowledge({ id: 'AwsSolutions-L1', reason: l1Reason });
      if (fn.role) {
        Validations.of(fn.role).acknowledge({ id: 'AwsSolutions-IAM4', reason: iam4Reason });
      }
    }
    // IAM5 only where a wildcard grant exists (the API + consumer + sync
    // secret grants).
    for (const fn of [apiFunction, consumerFunction, syncFunction]) {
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
    Validations.of(migrationProvider).acknowledge({ id: 'AwsSolutions-L1', reason: frameworkReason });
    Validations.of(migrationProvider).acknowledge({ id: 'AwsSolutions-IAM4', reason: frameworkReason });
    Validations.of(migrationProvider).acknowledge({ id: 'AwsSolutions-IAM5', reason: frameworkReason });
  }
}