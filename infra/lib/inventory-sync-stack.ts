import * as path from 'node:path';
import * as cdk from 'aws-cdk-lib';
import * as iam from 'aws-cdk-lib/aws-iam';
import * as lambda from 'aws-cdk-lib/aws-lambda';
import * as scheduler from 'aws-cdk-lib/aws-scheduler';
import * as secretsmanager from 'aws-cdk-lib/aws-secretsmanager';
import * as sqs from 'aws-cdk-lib/aws-sqs';
import * as cr from 'aws-cdk-lib/custom-resources';
import * as verifiedpermissions from 'aws-cdk-lib/aws-verifiedpermissions';
import { HttpMethod } from 'aws-cdk-lib/aws-apigatewayv2';
import { HttpLambdaIntegration } from 'aws-cdk-lib/aws-apigatewayv2-integrations';
import { LambdaInvoke } from 'aws-cdk-lib/aws-scheduler-targets';
import { CfnOutput, Duration, Tags, Validations } from 'aws-cdk-lib';
import { GalaxyHttpApi } from './constructs/galaxy-http-api';
import { GalaxyPythonFunction } from './constructs/galaxy-python-function';
import { bundledContentHash } from './cr-trigger';
import type { Construct } from 'constructs';

/**
 * The inventory-sync stack (add-inventory-sync task 8.2; design › §10 —
 * `Galaxy-dev-InventorySync`): the TMF637/638/639 inventory-update edge. The
 * HTTP API (authorizer seam **unset** — handler-side auth, D1), the router
 * Lambda, the SQS intake queue + DLQ + consumer Lambda (the async entry runs
 * the SAME accept module — one idempotent handler, D2), the reconciliation
 * sweeper Lambda (EventBridge Scheduler rate(1 minute) — ADR-0012, a PLAIN
 * Lambda, no durable execution), the DSQL-migration + assignment-seed custom
 * resource, and the three additive Cedar policies in the **existing** Verified
 * Permissions store.
 *
 * Deploy order: Foundation → Identity → ComponentIdentities → EventHub → … →
 * **InventorySync**. The two new stacks (InventorySync, InventorySimulator) are
 * independent of each other.
 *
 * **ADR-0004:** the dedicated M2M publisher client is **consumed, not
 * provisioned** here — its client id comes from the `ComponentIdentities`
 * registry stack (`m2mClientId` prop). The client SECRET stays in Secrets
 * Manager (`galaxy/dev/inventory-sync/m2m-client-secret`), written by the
 * ComponentIdentities provisioner, read at run time by `m2m.py` from the API,
 * consumer and sweeper functions, each with `GetSecretValue` scoped to the
 * secret path.
 *
 * **TM-IS-04 (the callback-secret split):** ONLY the API function carries
 * `GALAXY_CALLBACK_HMAC_SECRET_ARN` and the `callback-hmac` secret scope — the
 * consumer and sweeper never verify a callback (only the API function's
 * callback route does), so their env and grants drop it (they retain the
 * `m2m-client-secret` scope, which the shared accept module needs for dispatch
 * + publish on every path).
 *
 * **TM-IS-01 (the receiver secret):** the `CallbackHmacSecret`
 * (`galaxy/dev/inventory-sync/callback-hmac`) is the RECEIVER callback secret —
 * read ONLY by the API function's role. The simulator/live source of truth
 * signs its callback to the hub with the REGISTRY entry's callback secret (a
 * different secret, created by the InventorySimulator stack in the hub-managed
 * namespace); no external system holds this receiver secret.
 *
 * **T-18/AR-1 (async queue trust):** the queue is IAM-only — `SendMessage` is
 * granted ONLY to the dedicated submitter execution role created by this stack
 * (never a wildcard). Messages carry no caller token, so a principal with
 * `sqs:SendMessage` could submit instructions as any idempotency key; accepted
 * for the showcase with the queue policy as the control (design › §11 trust
 * note; threat-model T-18/AR-1). The submitter role ARN is output
 * (`SubmitterRoleArn`) for the cross-stack grant (the dev test harness assumes
 * it; change 6's orchestration will import it).
 */
export interface InventorySyncStackProps extends cdk.StackProps {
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
  /** The Cognito user pool ARN (Identity) — reserved per design › §10 (no
   * current consumer in this stack; kept for props-list fidelity). */
  readonly userPoolArn: string;
  /** The PKCE client id (Identity) — part of `GALAXY_AUTH_AUDIENCE`. */
  readonly webClientClientId: string;
  /** The hub publish-boundary URL (EventHub) — `GALAXY_HUB_PUBLISH_URL`
   * (ADR-0001: the only write path to the bus). */
  readonly hubPublishUrl: string;
  /** The client-credentials token endpoint (Identity) — `GALAXY_AUTH_TOKEN_ENDPOINT`. */
  readonly authTokenEndpoint: string;
  /**
   * The dedicated inventory-sync M2M publisher client id — **consumed** from
   * the `ComponentIdentities` registry stack (ADR-0004), not provisioned here.
   * A deploy-time token; `GALAXY_M2M_CLIENT_ID` + the
   * `inventorySyncPublishBinding` interpolation.
   */
  readonly m2mClientId: string;
  /**
   * The submitter system client id — the future orchestration M2M client, or
   * (for this change) the test client. Part of `GALAXY_AUTH_AUDIENCE` and
   * pinned by the `inventorySubmitUpdate` Cedar policy. Wired from the
   * ComponentIdentities `inventory-sync` entry (the only deploy-time client
   * token this change has; board m-0329).
   */
  readonly submitterClientId: string;
  /**
   * The IntegrationHub stack's `ApiUrl` output (add-integration-hub task
   * 10.3 — the D16 seam flip, resolving board red-flag m-0345): the fixed
   * base URL of the real hub for `GALAXY_HUB_SEAM='http'` (the dispatch
   * adapter's only outbound target — no caller-supplied URL is ever fetched,
   * T-8). A one-way cross-stack reference (InventorySync → IntegrationHub):
   * the hub's receiver-secret grants are deterministic ARNs (board m-0751),
   * so this edge cannot close a CFN cycle.
   */
  readonly hubApiUrl: string;
  /**
   * The product-ordering M2M client id (ComponentIdentities
   * PUBLISHER_REGISTRY, ADR-0004) — add-installed-base-read-and-adopt task
   * 7.1 (design › Security and IAM, D12). Two additive uses, both the
   * m-1252 per-caller-prop pattern (a CDK-interpolated token, never a
   * literal): (1) appended to the API function's `GALAXY_AUTH_AUDIENCE` so the
   * product-ordering lifecycle-intake read's bearer passes audience
   * validation; (2) pinned by the `inventoryReadInstalledBase` Cedar policy
   * (`principal == Client::"<this id>"`) — the lifecycle-intake read must pass
   * the fail-closed `readInstalledBase` gate. The product-ordering side needs
   * no change (it is the caller; its own client id + secret are delivered).
   */
  readonly productOrderingM2mClientId: string;
}

/** The deployed API base path (contract › servers; TMF637/638/639 v5). */
const API_BASE = '/tmf-api/inventorySyncManagement/v5';
/** The dedicated M2M client secret path (least-privilege `GetSecretValue` scope).
 * The client itself is provisioned by the ComponentIdentities registry (ADR-0004). */
const M2M_SECRET_NAME = 'galaxy/dev/inventory-sync/m2m-client-secret';
/** The RECEIVER callback HMAC secret path (TM-IS-01): read ONLY by the API
 * function's role (the hub/stub signs with it, the API function verifies). */
const CALLBACK_HMAC_SECRET_NAME = 'galaxy/dev/inventory-sync/callback-hmac';
/** The async intake queue + DLQ naming (design › §6). */
const INTAKE_QUEUE_NAME = 'galaxy-dev-inventory-sync-intake';
/** The adoption async-intake queue + DLQ naming (add-installed-base-read-and-
 * adopt task 7.2; design › Security and IAM — the dedicated adoption channel,
 * D8). IAM-only: the queue policy grants `sqs:SendMessage` ONLY to the
 * submitters' execution roles (TM-9/AR-1); messages carry no caller token, so
 * the queue is the authorization boundary for the async adoption entry. */
const ADOPTION_QUEUE_NAME = 'galaxy-dev-inventory-adoption-intake';
/** The dedicated submitter execution role (the async channel's sender
 * identity; AR-1 — the queue policy grants it `sqs:SendMessage` only). */
const SUBMITTER_ROLE_NAME = 'galaxy-dev-inventory-sync-submitter';

export class InventorySyncStack extends cdk.Stack {
  /**
   * The deployed API endpoint — consumed by the IntegrationHub stack's
   * `hub_caller` seed (the caller's callback URL base; design › §8.1, D16).
   */
  public readonly apiEndpoint: string;
  /**
   * The receiver callback HMAC secret's ARN (`galaxy/dev/inventory-sync/
   * callback-hmac`, TM-IS-01) — consumed by the HubSeed stack's `hub_caller`
   * seed (the caller's `receiver_secret_arn`; design › §8.2, D12). The
   * IntegrationHub stack's router/delivery-sweeper `GetSecretValue` grants do
   * NOT reference this export: they are deterministic ARN strings
   * (`galaxy/dev/inventory-sync/callback-hmac-*`, board m-0751), so no
   * IntegrationHub → InventorySync edge exists for task 10.3's seam flip to
   * close into a cycle.
   */
  public readonly callbackHmacSecretArn: string;
  /**
   * The receiver callback URL the hub's completion delivery POSTs to
   * (design › §4.4): the API endpoint + the base path + the
   * `callbacks/inventory-sync` route (the router dispatches the `callbacks`
   * family robustly to the base path). Seeded into `hub_caller.callback_url`.
   */
  public readonly callbackUrl: string;

  constructor(scope: Construct, id: string, props: InventorySyncStackProps) {
    super(scope, id, props);

    // One stack = one component group; the aspect checks this stack-level tag.
    Tags.of(this).add('component', 'inventory-sync');

    const region = this.region;
    const account = this.account;

    // -------------------------------------------------------- Cedar policies
    // Additive policies in the EXISTING policy store (design › §5; the
    // `GalaxyIdentity::Action` namespace; `name/`-prefixed VP names per the
    // delivered ICA fix). The role grants use the delivered ICA-08 pattern
    // (`principal is User && principal.roles.contains(...)` — a Client
    // principal has no `roles` attribute, so the type guard short-circuits the
    // roles lookup and fails closed instead of erroring).
    //
    // BUILD-STAGE CEDAR VERIFICATION (the m-0015 lesson — moto cannot prove
    // this): at deploy smoke the order-operations role is ACCEPTED on commands,
    // a user without the action is denied 403, a SYSTEM CLIENT is denied on the
    // assignment change, and the publisher client claiming another source
    // component is rejected at the hub boundary.

    // name/inventorySubmitUpdate — the order-operations role AND the pinned
    // submitter system client are granted the instruction lifecycle (submit,
    // cancel, retry). <ClientId> is interpolated by CDK from the
    // ComponentIdentities output (deploy-time token), never a literal.
    const submitUpdateStatement =
      `permit(principal, action == GalaxyIdentity::Action::"submitInventoryUpdate", resource) ` +
      'when { (principal is User && principal.roles.contains("order-operations")) ' +
      `|| principal == Client::"${props.submitterClientId}" };`;

    // name/inventoryManageAssignment — admin and order-operations ONLY; system
    // clients are DELIBERATELY EXCLUDED (a machine never repoints a source of
    // truth; design › §5/§11). Admin is also covered by the delivered
    // `adminFullAccess` blanket permit; naming it here documents the intent.
    const manageAssignmentStatement =
      'permit(principal, action == GalaxyIdentity::Action::"manageInventoryAssignment", resource) ' +
      'when { principal is User && (principal.roles.contains("admin") ' +
      '|| principal.roles.contains("order-operations")) };';

    // name/inventorySyncPublishBinding — pins the dedicated publisher client to
    // sourceComponent == "inventory-sync" (ADR-0003; the delivered
    // publish-binding precedent).
    const publishBindingStatement =
      `permit(principal == Client::"${props.m2mClientId}", ` +
      'action == GalaxyIdentity::Action::"publishEvent", resource) ' +
      'when { context.sourceComponent == "inventory-sync" };';

    new verifiedpermissions.CfnPolicy(this, 'InventorySubmitUpdate', {
      policyStoreId: props.policyStoreId,
      name: 'name/inventorySubmitUpdate',
      definition: { static: { statement: submitUpdateStatement } },
    });
    new verifiedpermissions.CfnPolicy(this, 'InventoryManageAssignment', {
      policyStoreId: props.policyStoreId,
      name: 'name/inventoryManageAssignment',
      definition: { static: { statement: manageAssignmentStatement } },
    });
    new verifiedpermissions.CfnPolicy(this, 'InventorySyncPublishBinding', {
      policyStoreId: props.policyStoreId,
      name: 'name/inventorySyncPublishBinding',
      definition: { static: { statement: publishBindingStatement } },
    });

    // ---- add-installed-base-read-and-adopt (task 7.1; design › Security and
    // IAM). Four additive policies for the installed-base reads + the adoption
    // lifecycle. The role grants use the delivered ICA-08 pattern
    // (`principal is User && principal.roles.contains(...)`). The
    // product-ordering M2M client id is CDK-interpolated from the
    // ComponentIdentities token (never a literal — the m-1252 pattern).
    //
    // ROLE-NAME NOTE (board red-flag m-2315; factory arbitration m-2317):
    // the design's policy text originally named the roles hyphenated
    // (`order-operations` / `integration`), but the Cedar `roles` attribute is
    // the verbatim `cognito:groups` claim (no normalization in py-common
    // policy.py) and the delivered Cognito groups are camelCase
    // (`orderOperations` / `integrationEngineer` / `admin`) — the hyphenated
    // names match no group, so those role-keyed permits fail closed (deny) for
    // the intended personas. The factory arbitrated camelCase (m-2317): these
    // four policies use `orderOperations` / `integrationEngineer` / `admin`,
    // matching the delivered groups and the Identity stack's working policies
    // (`orchestrationReadAccess` / `productOrderAuditReadAccess`). The
    // REMAINING hyphenated usages — the delivered `inventorySubmitUpdate` /
    // `inventoryManageAssignment` in this stack, `billingSubmitInstruction` /
    // `billingManageInstruction` (billing-bridge), and the reference-data
    // `manageReferenceData` policies (product-catalog / service-catalog) —
    // are routed to a dedicated platform-hygiene pass that MUST land before
    // those changes deploy; they are deliberately NOT touched here (scope
    // discipline). The security-critical requirement (SR-TM-1: exclude
    // customerProjectManager + system clients) holds either way.
    //
    // BUILD-STAGE CEDAR VERIFICATION (the m-0015 lesson — moto cannot prove
    // this): at deploy smoke the orderOperations role is ACCEPTED on the
    // adoption commands, `customerProjectManager` is DENIED 403 on
    // `viewAdoptionBatch` (the SR-TM-1 PM-enumeration regression pin), the
    // product-ordering M2M client is DENIED on the adoption reads/commands and
    // ACCEPTED on `readInstalledBase` (the new edge), and a system client is
    // denied on `manageAdoptionBatch`.

    // name/inventoryReadInstalledBase — the live installed-base reads. The
    // orderOperations + integrationEngineer + admin roles AND the pinned
    // product-ordering M2M client (the lifecycle-intake read must pass the
    // 403 gate — D12). Admin is additionally covered by the delivered
    // `adminFullAccess` blanket permit; naming the role documents intent.
    // `customerProjectManager` is deliberately NOT granted (TM-2: a PM must not
    // enumerate other customers' installed-base entries).
    //
    // PAREN BALANCE FIX: the design's policy text (design › Security and IAM)
    // opens an outer `(` after `when {` but never closes it — the balanced-
    // parens guard (the m-0015 deploy-failure lesson) caught it at test time.
    // The closing `)` is added before the `}` so the condition reads
    // `(principal is User && (roles) || principal == Client::"<id>")` — Cedar's
    // `&&` binds tighter than `||`, so this is `(User with a role) OR (the
    // pinned PO client)`, exactly the design's intent.
    const readInstalledBaseStatement =
      'permit(principal, action == GalaxyIdentity::Action::"readInstalledBase", resource) ' +
      'when { (principal is User && (principal.roles.contains("orderOperations") ' +
      '|| principal.roles.contains("integrationEngineer") ' +
      '|| principal.roles.contains("admin")) ' +
      `|| principal == Client::"${props.productOrderingM2mClientId}") };`;

    // name/inventorySubmitAdoptionBatch — the sync adoption create. The
    // orderOperations role (the demo submitter is a user role); system clients
    // are pinned ONLY if explicitly listed (the publish-binding precedent — an
    // unlisted system client is denied; none is listed for this change, so no
    // Client:: pin appears). Admin rides the delivered blanket permit.
    const submitAdoptionBatchStatement =
      'permit(principal, action == GalaxyIdentity::Action::"submitAdoptionBatch", resource) ' +
      'when { principal is User && principal.roles.contains("orderOperations") };';

    // name/inventoryManageAdoptionBatch — cancel/retry. Admin + orderOperations
    // ONLY; system clients are DELIBERATELY EXCLUDED (the
    // `manageInventoryAssignment` precedent: a machine never drives fallout
    // recovery). Admin is additionally covered by the blanket permit; naming it
    // documents intent.
    const manageAdoptionBatchStatement =
      'permit(principal, action == GalaxyIdentity::Action::"manageAdoptionBatch", resource) ' +
      'when { principal is User && (principal.roles.contains("admin") ' +
      '|| principal.roles.contains("orderOperations")) };';

    // name/inventoryViewAdoptionBatch — the SR-TM-1 read gate. Batches/entries
    // carry cross-customer inventory payloads and inventory-sync's audience is
    // the shared PKCE web client serving both Studio and Project Portal, so an
    // auth-only read would let any pool user — including customerProjectManager
    // — enumerate other customers' estates (§8.6). This mirrors the delivered
    // `viewOrchestrationData` precedent (reads gated, deliberately NOT granted
    // to customerProjectManager) and closes the asymmetry with
    // `readInstalledBase`. `customerProjectManager` and system clients are
    // excluded (`['User']` principal types — fail closed); the pinned
    // product-ordering M2M client is NOT granted (the lifecycle-intake reads go
    // through `readInstalledBase`, not batch reads).
    const viewAdoptionBatchStatement =
      'permit(principal, action == GalaxyIdentity::Action::"viewAdoptionBatch", resource) ' +
      'when { principal is User && (principal.roles.contains("orderOperations") ' +
      '|| principal.roles.contains("integrationEngineer") ' +
      '|| principal.roles.contains("admin")) };';

    new verifiedpermissions.CfnPolicy(this, 'InventoryReadInstalledBase', {
      policyStoreId: props.policyStoreId,
      name: 'name/inventoryReadInstalledBase',
      definition: { static: { statement: readInstalledBaseStatement } },
    });
    new verifiedpermissions.CfnPolicy(this, 'InventorySubmitAdoptionBatch', {
      policyStoreId: props.policyStoreId,
      name: 'name/inventorySubmitAdoptionBatch',
      definition: { static: { statement: submitAdoptionBatchStatement } },
    });
    new verifiedpermissions.CfnPolicy(this, 'InventoryManageAdoptionBatch', {
      policyStoreId: props.policyStoreId,
      name: 'name/inventoryManageAdoptionBatch',
      definition: { static: { statement: manageAdoptionBatchStatement } },
    });
    new verifiedpermissions.CfnPolicy(this, 'InventoryViewAdoptionBatch', {
      policyStoreId: props.policyStoreId,
      name: 'name/inventoryViewAdoptionBatch',
      definition: { static: { statement: viewAdoptionBatchStatement } },
    });

    // ------------------------------------------------- receiver callback secret
    // TM-IS-01: the RECEIVER callback HMAC secret — read ONLY by the API
    // function's role (the hub/stub signs leg 2 with it, the API function
    // verifies). Created with a generated placeholder value (galaxy-aws-deploy
    // skill: secrets are created empty/placeholder; a human sets the real value
    // through Studio or the console — the test-scoped stub reads whatever value
    // is present, so the generated value is immediately functional).
    const callbackHmacSecret = new secretsmanager.Secret(this, 'CallbackHmacSecret', {
      secretName: CALLBACK_HMAC_SECRET_NAME,
      description:
        'Galaxy inventory-sync RECEIVER callback HMAC secret (TM-IS-01) — hub/stub signs, ' +
        'API function verifies; placeholder value, set the real one via Studio/console',
      generateSecretString: {
        excludePunctuation: true,
        passwordLength: 64,
      },
    });
    this.callbackHmacSecretArn = callbackHmacSecret.secretArn;

    // ------------------------------------------------- DSQL migrations (CR)
    // Applies the bundled inventory-sync migrations (inventory_update,
    // inventory_projection, inventory_assignment, inventory_fallout + their
    // async indexes, and the inventory_sync_outbox table derived from py-common's
    // OUTBOX_DDL) — byte-identical copies of
    // `services/inventory-sync/migrations/` + `services/inventory-sync/outbox/`,
    // proven by the lambda's parity test. Idempotent (`schema_migrations`
    // ledger). The handler ALSO seeds the three inventory assignments
    // (product/service → the simulator registry entry, resource → NULL;
    // `ON CONFLICT DO NOTHING`, so a re-deploy never wipes an operator's change).
    const migrationFunction = new GalaxyPythonFunction(this, 'MigrationFunction', {
      component: 'inventory-sync',
      entry: path.join(__dirname, '..', 'lambda', 'inventory-sync-migrations'),
      handler: 'galaxy_inventory_sync_migrations.handler.lambda_handler',
      description: 'Galaxy inventory-sync DSQL migration + seed custom resource (add-inventory-sync)',
      timeout: Duration.minutes(5),
      environment: {
        GALAXY_DSQL_HOST: props.dsqlClusterEndpoint,
        GALAXY_DSQL_REGION: region,
        // ICA-12: connects as the `admin` DSQL role (the delivered pattern;
        // a custom role would need a CREATE ROLE bootstrap no stack performs).
        GALAXY_DSQL_USER: 'admin',
      },
      policyStatements: [
        // Migration function: DSQL connect only (design › §10 — no SQS, no VP,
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
      resourceType: 'Custom::GalaxyInventorySyncMigrations',
      // Content trigger (board m-2078): the hash of the bundled migration set
      // (the Lambda's shipped `src/`). CFN re-invokes a custom resource only on
      // a PROPERTY change, never on a Lambda-code-only update, so without this
      // the CR would not re-run when a change bundles new migrations into the
      // existing stack. The handler is idempotent (`schema_migrations` ledger).
      properties: { contentHash: bundledContentHash(migrationFunction.entry) },
    });

    // --------------------------------------------------------- intake API (D1)
    // The authorizer seam is deliberately UNSET (design › D1: handler-side
    // RS256/JWKS auth via `tmf_handler(auth=AuthConfig(...))`, so the 401 log
    // carries the request's correlation id). The stage throttle is the default
    // (rate 100 / burst 50 — T-22), set explicitly to match the delivered APIs.
    const inventorySyncApi = new GalaxyHttpApi(this, 'InventorySyncApi', {
      component: 'inventory-sync',
      apiName: 'galaxy-dev-inventory-sync',
      description: 'Galaxy inventory-sync API (TMF637/638/639 inventory updates)',
      throttle: { rateLimit: 100, burstLimit: 50 },
    });
    this.apiEndpoint = inventorySyncApi.api.apiEndpoint;
    // The hub's completion delivery POSTs the signed result here (design ›
    // §4.4; the router dispatches the `callbacks` family robustly to the base
    // path). Seeded into the IntegrationHub stack's `hub_caller` row.
    this.callbackUrl = `${this.apiEndpoint}${API_BASE}/callbacks/inventory-sync`;

    // The retry-policy env vars (design › §3.3 defaults) — set on every function
    // that dispatches (the API inline dispatch, the consumer inline dispatch,
    // the sweeper re-dispatch).
    const retryPolicyEnv = {
      GALAXY_INVENTORY_MAX_ATTEMPTS: '3',
      GALAXY_INVENTORY_BACKOFF_INITIAL: '2',
      GALAXY_INVENTORY_BACKOFF_COEFFICIENT: '2.0',
      GALAXY_INVENTORY_BACKOFF_MAX: '60',
      GALAXY_INVENTORY_CONFIRMATION_TIMEOUT: '30',
      GALAXY_INVENTORY_DISPATCH_GRACE: '30',
    };

    // add-installed-base-read-and-adopt (task 7.1; design › Configuration). The
    // adoption batch-size ceiling + the inline dispatch chunk size. The
    // Configuration table sets MAX_ENTRIES on the API + adoption consumer and
    // CHUNK on the API + adoption consumer + sweeper; the task's exit criterion
    // names BOTH vars on "API + consumer + sweeper", so both are set on all
    // three (the sweeper never accepts a batch, so reading MAX_ENTRIES there is
    // a harmless no-op — the config module defaults it regardless). The
    // delivered instruction consumer (consumer.py) runs the inventory-update
    // accept module and reads neither var, so it is NOT wired here.
    const adoptionEnv = {
      GALAXY_INVENTORY_ADOPTION_MAX_ENTRIES: '200',
      GALAXY_INVENTORY_ADOPTION_CHUNK: '10',
    };

    // The router Lambda (design › §5 — `inventory_sync.router.handler`
    // dispatches by path to the per-route tmf_handler handlers; every command
    // traverses `submitInventoryUpdate` / `manageInventoryAssignment` fail
    // closed).
    const apiFunction = new GalaxyPythonFunction(this, 'InventorySyncApiFunction', {
      component: 'inventory-sync',
      entry: path.join(__dirname, '..', '..', 'services', 'inventory-sync'),
      handler: 'inventory_sync.router.handler',
      description: 'Galaxy inventory-sync handlers (add-inventory-sync)',
      timeout: Duration.seconds(30),
      environment: {
        GALAXY_DSQL_HOST: props.dsqlClusterEndpoint,
        GALAXY_DSQL_REGION: region,
        GALAXY_DSQL_USER: 'admin',
        GALAXY_VP_POLICY_STORE_ID: props.policyStoreId,
        GALAXY_AUTH_ISSUER: `https://cognito-idp.${region}.amazonaws.com/${props.userPoolId}`,
        GALAXY_AUTH_JWKS_URL: `https://cognito-idp.${region}.amazonaws.com/${props.userPoolId}/.well-known/jwks.json`,
        // Allowed aud/client_id: the PKCE web client id + the submitter system
        // client id (design › §5 — the two accepted caller kinds; both are
        // Identity/ComponentIdentities tokens resolved at deploy) + the
        // product-ordering M2M client id (add-installed-base-read-and-adopt
        // task 7.1; D12 — the lifecycle-intake installed-base read's bearer,
        // the m-1252 per-caller-prop pattern, never a literal).
        GALAXY_AUTH_AUDIENCE: `${props.webClientClientId},${props.submitterClientId},${props.productOrderingM2mClientId}`,
        IDEMPOTENCY_TABLE_NAME: props.idempotencyTableName,
        // The hub publish boundary (ADR-0001): the only write path to the bus.
        GALAXY_HUB_PUBLISH_URL: props.hubPublishUrl,
        // The dedicated M2M publisher client (ADR-0003/0004 — consumed from
        // ComponentIdentities). The client SECRET stays in Secrets Manager
        // (read at run time by m2m.py, never an env var).
        GALAXY_M2M_CLIENT_ID: props.m2mClientId,
        GALAXY_AUTH_TOKEN_ENDPOINT: props.authTokenEndpoint,
        // The hub seam (D5/D16 — task 10.3 flip): `http` — the real hub at
        // the fixed GALAXY_HUB_URL (the IntegrationHub stack's ApiUrl output).
        // The test-scoped stub is retired (never bundled; deps.get_hub_seam()
        // raises for any seam other than `http`).
        GALAXY_HUB_SEAM: 'http',
        GALAXY_HUB_URL: props.hubApiUrl,
        // TM-IS-04: the RECEIVER callback HMAC secret ARN — API function ONLY
        // (the consumer and sweeper never verify a callback).
        GALAXY_CALLBACK_HMAC_SECRET_ARN: callbackHmacSecret.secretArn,
        ...retryPolicyEnv,
        // add-installed-base-read-and-adopt (task 7.1): the adoption batch-size
        // ceiling + inline dispatch chunk size (design › Configuration).
        ...adoptionEnv,
        // GALAXY_POLICY_FORCE_FAIL is NEVER set here (test-only toggle).
      },
      policyStatements: [
        // DSQL (design › §10). ICA-12: the `admin` role requires DbConnectAdmin;
        // DbConnect kept as the baseline connect grant.
        new iam.PolicyStatement({
          actions: ['dsql:DbConnect', 'dsql:DbConnectAdmin'],
          resources: [props.dsqlClusterArn],
        }),
        // The two fail-closed Cedar decisions (`submitInventoryUpdate`,
        // `manageInventoryAssignment`). The resource is the policy store's
        // ACTUAL ARN (passed from the identity stack), not a hand-built string.
        new iam.PolicyStatement({
          actions: ['verifiedpermissions:IsAuthorized'],
          resources: [props.policyStoreArn],
        }),
        // Powertools idempotency: ALL FIVE verbs (the m-0015 lesson — a missing
        // verb 500s with AccessDenied at deploy smoke). GetItem read, PutItem
        // in-progress, UpdateItem success/failure, ConditionCheckItem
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
        // The dedicated M2M client secret + the RECEIVER callback HMAC secret
        // (TM-IS-01/04 — the API function is the ONLY role that reads the
        // receiver secret). The wildcards are confined to the inventory-sync
        // secret paths (Secrets Manager ARNs carry a random suffix).
        new iam.PolicyStatement({
          actions: ['secretsmanager:GetSecretValue'],
          resources: [
            `arn:aws:secretsmanager:${region}:${account}:secret:${M2M_SECRET_NAME}*`,
            `arn:aws:secretsmanager:${region}:${account}:secret:${CALLBACK_HMAC_SECRET_NAME}*`,
          ],
        }),
        // NO SQS grant (design › §10 — the API function never touches the
        // queue) and NO events:PutEvents grant: publication goes through the
        // hub's HTTP publish boundary (ADR-0001), never direct IAM.
      ],
    });

    // Wire the contract route (contracts/openapi/inventory-sync.yaml, base
    // path /tmf-api/inventorySyncManagement/v5) to the router Lambda: one
    // proxy route covering every method + sub-resource (the router dispatches).
    const integration = new HttpLambdaIntegration('InventorySyncIntegration', apiFunction);
    inventorySyncApi.api.addRoutes({
      path: `${API_BASE}/{proxy+}`,
      methods: [HttpMethod.ANY],
      integration,
    });

    // --------------------------------------------- intake queue + DLQ + ESM (§6)
    // The async entry: a standard SQS queue (+ DLQ, maxReceiveCount 5 —
    // AGENTS.md §2.4) and the consumer Lambda (SQS event source) running the
    // SAME accept module as the sync endpoint (one idempotent handler; the
    // required `Idempotency-Key` message attribute makes redelivery safety
    // universal — design › §6).
    const intakeDlq = new sqs.Queue(this, 'IntakeDlq', {
      queueName: `${INTAKE_QUEUE_NAME}-dlq`,
      retentionPeriod: Duration.days(14),
    });
    const intakeQueue = new sqs.Queue(this, 'IntakeQueue', {
      queueName: INTAKE_QUEUE_NAME,
      retentionPeriod: Duration.days(4),
      // The ESM's visibility timeout must exceed the worst-case batch
      // invocation: batch 10 × the consumer's 60 s timeout = 600 s ceiling;
      // 300 s covers the realistic case and a redelivered in-flight message is
      // safe — UNIQUE(idempotency_key) is the complete redelivery guard.
      visibilityTimeout: Duration.seconds(300),
      deadLetterQueue: { queue: intakeDlq, maxReceiveCount: 5 },
    });

    // SSL-only enforcement (AwsSolutions-SQS4): deny any non-TLS request. The
    // submitter's SendMessage and the ESM both use HTTPS, so this never blocks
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

    // ------------------------------------------- submitter role + scoped grant
    // AR-1 / T-18: the async channel's sender identity. This stack CREATES the
    // dedicated submitter execution role (no existing stack owns one — the
    // future orchestration stack is change 6; board m-0329). Its trust is the
    // account root, so the dev test harness (deployer credentials) and the
    // future orchestration can assume it; the queue policy STILL restricts
    // `sqs:SendMessage` to this role only (never a wildcard). The role ARN is
    // output (`SubmitterRoleArn`) for the cross-stack grant.
    const submitterRole = new iam.Role(this, 'SubmitterRole', {
      roleName: SUBMITTER_ROLE_NAME,
      description:
        'Galaxy inventory-sync async submitter (the queue policy grants it sqs:SendMessage only - AR-1)',
      assumedBy: new iam.AccountPrincipal(account),
    });
    // The scoped cross-stack grant: `sqs:SendMessage` on the intake queue ONLY
    // (grantSendMessages scopes the policy to the queue ARN — never a wildcard).
    intakeQueue.grantSendMessages(submitterRole);

    // The consumer Lambda (design › §6 — `inventory_sync.consumer.handler`, the
    // SQS event-source entry). Env: the API function's env MINUS ONLY the
    // JWT/Cedar/idempotency vars AND minus `GALAXY_CALLBACK_HMAC_SECRET_ARN`
    // (TM-IS-04 — the consumer never verifies a callback) — it RETAINS
    // GALAXY_M2M_CLIENT_ID, GALAXY_AUTH_TOKEN_ENDPOINT, GALAXY_HUB_PUBLISH_URL
    // and GALAXY_HUB_SEAM, because the shared accept module reads the M2M
    // secret and dispatches on the queue path too. No JWT/Cedar step on the
    // queue path — the queue policy is the authorization boundary (AR-1).
    const consumerFunction = new GalaxyPythonFunction(this, 'InventorySyncConsumerFunction', {
      component: 'inventory-sync',
      entry: path.join(__dirname, '..', '..', 'services', 'inventory-sync'),
      handler: 'inventory_sync.consumer.handler',
      description: 'Galaxy inventory-sync async consumer (add-inventory-sync)',
      // Batch 10 × per-message work (DSQL transactions + inline dispatch):
      // 60 s gives the batch headroom inside one invocation.
      timeout: Duration.seconds(60),
      environment: {
        GALAXY_DSQL_HOST: props.dsqlClusterEndpoint,
        GALAXY_DSQL_REGION: region,
        GALAXY_DSQL_USER: 'admin',
        // RETAINED (the shared accept module's dispatch + post-commit publish
        // need the M2M identity on the queue path too).
        GALAXY_HUB_PUBLISH_URL: props.hubPublishUrl,
        GALAXY_M2M_CLIENT_ID: props.m2mClientId,
        GALAXY_AUTH_TOKEN_ENDPOINT: props.authTokenEndpoint,
        // D16 seam flip (task 10.3): `http` — the real hub (the shared accept
        // module dispatches on the queue path too).
        GALAXY_HUB_SEAM: 'http',
        GALAXY_HUB_URL: props.hubApiUrl,
        ...retryPolicyEnv,
        // DROPPED (the queue path has no JWT/Cedar/idempotency step):
        // GALAXY_AUTH_ISSUER, GALAXY_AUTH_JWKS_URL, GALAXY_AUTH_AUDIENCE,
        // GALAXY_VP_POLICY_STORE_ID, IDEMPOTENCY_TABLE_NAME.
        // DROPPED (TM-IS-04 — the consumer never verifies a callback):
        // GALAXY_CALLBACK_HMAC_SECRET_ARN.
        // GALAXY_POLICY_FORCE_FAIL is NEVER set here (test-only toggle).
      },
      policyStatements: [
        // DSQL: the same cluster grants as the API function (the consumer runs
        // the same accept module — design › §10).
        new iam.PolicyStatement({
          actions: ['dsql:DbConnect', 'dsql:DbConnectAdmin'],
          resources: [props.dsqlClusterArn],
        }),
        // The dedicated M2M client secret — scoped to the m2m path ONLY
        // (TM-IS-04: NO callback-secret scope; the consumer never verifies a
        // callback).
        new iam.PolicyStatement({
          actions: ['secretsmanager:GetSecretValue'],
          resources: [
            `arn:aws:secretsmanager:${region}:${account}:secret:${M2M_SECRET_NAME}*`,
          ],
        }),
        // NO VP, NO DynamoDB (no gateway on the queue path), NO JWT
        // verification (design › §10). SQS consume is granted below via
        // grantConsumeMessages (queue + DLQ).
      ],
    });

    // The consumer's ESM grants: ReceiveMessage/DeleteMessage on the intake
    // queue + DLQ ONLY (design › §10). grantConsumeMessages grants exactly
    // those two verbs per queue.
    intakeQueue.grantConsumeMessages(consumerFunction);
    intakeDlq.grantConsumeMessages(consumerFunction);

    // The event source mapping (design › §6: batch size 10,
    // ReportBatchItemFailures — one bad message must not redeliver the whole
    // batch).
    new lambda.EventSourceMapping(this, 'InventorySyncConsumerEsm', {
      eventSourceArn: intakeQueue.queueArn,
      target: consumerFunction,
      batchSize: 10,
      reportBatchItemFailures: true,
    });

    // ----------------------- adoption intake queue + DLQ + consumer (7.2) ----
    // add-installed-base-read-and-adopt task 7.2 (design › Security and IAM —
    // the dedicated adoption channel, D8; threat-model TM-9/AR-1). The async
    // adoption entry: a standard SQS queue (+ DLQ, maxReceiveCount 5 —
    // AGENTS.md §2.4) and the adoption consumer Lambda (SQS event source)
    // running the SAME adoption accept module as the sync endpoint
    // (`inventory_sync.adoption_consumer.handler` → `accept_adoption_async` —
    // no idempotency gateway, no Cedar: the queue policy is the authorization
    // boundary). The required `Idempotency-Key` message attribute makes
    // redelivery safety universal (UNIQUE(idempotency_key) is the complete
    // cross-entry guard).
    const adoptionDlq = new sqs.Queue(this, 'AdoptionIntakeDlq', {
      queueName: `${ADOPTION_QUEUE_NAME}-dlq`,
      retentionPeriod: Duration.days(14),
    });
    const adoptionQueue = new sqs.Queue(this, 'AdoptionIntakeQueue', {
      queueName: ADOPTION_QUEUE_NAME,
      retentionPeriod: Duration.days(4),
      // The ESM's visibility timeout must exceed the worst-case batch
      // invocation: batch 10 × the consumer's 60 s timeout = 600 s ceiling;
      // 300 s covers the realistic case and a redelivered in-flight message is
      // safe — UNIQUE(idempotency_key) is the complete redelivery guard.
      visibilityTimeout: Duration.seconds(300),
      deadLetterQueue: { queue: adoptionDlq, maxReceiveCount: 5 },
    });

    // SSL-only enforcement (AwsSolutions-SQS4): deny any non-TLS request. The
    // submitter's SendMessage and the ESM both use HTTPS, so this never blocks
    // a legitimate caller.
    adoptionQueue.addToResourcePolicy(
      new iam.PolicyStatement({
        effect: iam.Effect.DENY,
        principals: [new iam.AnyPrincipal()],
        actions: ['sqs:*'],
        resources: [adoptionQueue.queueArn],
        conditions: { Bool: { 'aws:SecureTransport': 'false' } },
      }),
    );

    // TM-9/AR-1 (the scoped cross-stack grant): `sqs:SendMessage` on the
    // adoption queue ONLY, to the dedicated submitter execution role created
    // above (never a wildcard). The queue policy admits NO broader principal
    // than the delivered intake queue (the infra test asserts this): the
    // submitter role is the single sender identity for both async channels.
    adoptionQueue.grantSendMessages(submitterRole);

    // The adoption consumer Lambda (design › Security and IAM least-privilege
    // table). Env: the delivered consumer's env (which already drops the
    // JWT/Cedar/idempotency vars AND `GALAXY_CALLBACK_HMAC_SECRET_ARN` —
    // TM-IS-04) PLUS the adoption batch-size ceiling + inline dispatch chunk
    // (task 7.1). It RETAINS GALAXY_M2M_CLIENT_ID, GALAXY_AUTH_TOKEN_ENDPOINT,
    // GALAXY_HUB_PUBLISH_URL and GALAXY_HUB_SEAM/GALAXY_HUB_URL, because the
    // shared adoption accept module dispatches through the hub seam and
    // publishes via the boundary on the queue path too. No JWT/Cedar step on
    // the queue path — the queue policy is the authorization boundary (AR-1).
    const adoptionConsumerFunction = new GalaxyPythonFunction(this, 'InventoryAdoptionConsumerFunction', {
      component: 'inventory-sync',
      entry: path.join(__dirname, '..', '..', 'services', 'inventory-sync'),
      handler: 'inventory_sync.adoption_consumer.handler',
      description: 'Galaxy inventory-sync adoption async consumer (add-installed-base-read-and-adopt)',
      // Batch 10 × per-message work (DSQL transactions + inline dispatch):
      // 60 s gives the batch headroom inside one invocation.
      timeout: Duration.seconds(60),
      environment: {
        GALAXY_DSQL_HOST: props.dsqlClusterEndpoint,
        GALAXY_DSQL_REGION: region,
        GALAXY_DSQL_USER: 'admin',
        // RETAINED (the shared accept module's dispatch + post-commit publish
        // need the M2M identity on the queue path too).
        GALAXY_HUB_PUBLISH_URL: props.hubPublishUrl,
        GALAXY_M2M_CLIENT_ID: props.m2mClientId,
        GALAXY_AUTH_TOKEN_ENDPOINT: props.authTokenEndpoint,
        // The http seam — the shared accept module dispatches on the queue path.
        GALAXY_HUB_SEAM: 'http',
        GALAXY_HUB_URL: props.hubApiUrl,
        ...retryPolicyEnv,
        // add-installed-base-read-and-adopt (task 7.1): the adoption batch-size
        // ceiling + inline dispatch chunk size (design › Configuration).
        ...adoptionEnv,
        // DROPPED (the queue path has no JWT/Cedar/idempotency step):
        // GALAXY_AUTH_ISSUER, GALAXY_AUTH_JWKS_URL, GALAXY_AUTH_AUDIENCE,
        // GALAXY_VP_POLICY_STORE_ID, IDEMPOTENCY_TABLE_NAME.
        // DROPPED (TM-IS-04 — the consumer never verifies a callback):
        // GALAXY_CALLBACK_HMAC_SECRET_ARN.
        // GALAXY_POLICY_FORCE_FAIL is NEVER set here (test-only toggle).
      },
      policyStatements: [
        // DSQL: the same cluster grants as the API function (the consumer runs
        // the same adoption accept module — design › Security and IAM).
        new iam.PolicyStatement({
          actions: ['dsql:DbConnect', 'dsql:DbConnectAdmin'],
          resources: [props.dsqlClusterArn],
        }),
        // The dedicated M2M client secret — scoped to the m2m path ONLY
        // (TM-IS-04: NO callback-secret scope; the consumer never verifies a
        // callback). NO lambda:InvokeFunction (no durable execution), NO
        // events:PutEvents (publishes via the boundary), NO VP, NO DynamoDB.
        new iam.PolicyStatement({
          actions: ['secretsmanager:GetSecretValue'],
          resources: [
            `arn:aws:secretsmanager:${region}:${account}:secret:${M2M_SECRET_NAME}*`,
          ],
        }),
        // SQS consume is granted below via grantConsumeMessages (queue + DLQ).
      ],
    });

    // The adoption consumer's ESM grants: ReceiveMessage/DeleteMessage on the
    // adoption queue + DLQ ONLY. grantConsumeMessages grants exactly those two
    // verbs per queue.
    adoptionQueue.grantConsumeMessages(adoptionConsumerFunction);
    adoptionDlq.grantConsumeMessages(adoptionConsumerFunction);

    // The event source mapping (batch size 10, ReportBatchItemFailures — one
    // bad message must not redeliver the whole batch).
    new lambda.EventSourceMapping(this, 'InventoryAdoptionConsumerEsm', {
      eventSourceArn: adoptionQueue.queueArn,
      target: adoptionConsumerFunction,
      batchSize: 10,
      reportBatchItemFailures: true,
    });

    // --------------------------------------------- reconciliation sweeper (§7)
    // The ADR-0012 lifecycle driver: a PLAIN Lambda (not a durable execution),
    // invoked by EventBridge Scheduler rate(1 minute). Env: the consumer's env
    // (the sweeper has no SQS-specific vars to drop — the queue comes from the
    // ESM, not env) and MINUS `GALAXY_CALLBACK_HMAC_SECRET_ARN` (TM-IS-04 —
    // the sweeper never verifies a callback either). NO SQS, NO VP, NO
    // DynamoDB (the sweeper acts on committed state, no Cedar, no gateway).
    const sweeperFunction = new GalaxyPythonFunction(this, 'InventorySyncSweeperFunction', {
      component: 'inventory-sync',
      entry: path.join(__dirname, '..', '..', 'services', 'inventory-sync'),
      handler: 'inventory_sync.sweeper.handler',
      description: 'Galaxy inventory-sync reconciliation sweeper (add-inventory-sync)',
      timeout: Duration.minutes(5),
      environment: {
        GALAXY_DSQL_HOST: props.dsqlClusterEndpoint,
        GALAXY_DSQL_REGION: region,
        GALAXY_DSQL_USER: 'admin',
        GALAXY_HUB_PUBLISH_URL: props.hubPublishUrl,
        GALAXY_M2M_CLIENT_ID: props.m2mClientId,
        GALAXY_AUTH_TOKEN_ENDPOINT: props.authTokenEndpoint,
        // D16 seam flip (task 10.3): `http` — the real hub (the sweeper's
        // polling fallback posts to {GALAXY_HUB_URL}/poll).
        GALAXY_HUB_SEAM: 'http',
        GALAXY_HUB_URL: props.hubApiUrl,
        ...retryPolicyEnv,
        // add-installed-base-read-and-adopt (task 7.1; design › Configuration):
        // the inline dispatch chunk size the sweeper's re-dispatch reads; the
        // ceiling is set too (the task's exit criterion names both on API +
        // consumer + sweeper — the sweeper never accepts a batch, so reading it
        // is a harmless no-op).
        ...adoptionEnv,
        // DROPPED (TM-IS-04 — the sweeper never verifies a callback):
        // GALAXY_CALLBACK_HMAC_SECRET_ARN.
        // GALAXY_POLICY_FORCE_FAIL is NEVER set here (test-only toggle).
      },
      policyStatements: [
        // DSQL connect only (design › §10 — the sweeper scans + re-dispatches
        // against committed state).
        new iam.PolicyStatement({
          actions: ['dsql:DbConnect', 'dsql:DbConnectAdmin'],
          resources: [props.dsqlClusterArn],
        }),
        // The dedicated M2M client secret — scoped to the m2m path ONLY
        // (TM-IS-04: NO callback-secret scope). NO SQS, NO VP, NO DynamoDB.
        new iam.PolicyStatement({
          actions: ['secretsmanager:GetSecretValue'],
          resources: [
            `arn:aws:secretsmanager:${region}:${account}:secret:${M2M_SECRET_NAME}*`,
          ],
        }),
      ],
    });

    // The Scheduler rule (rate(1 minute) — `sweeper_interval`, design › §3.3)
    // targeting the sweeper function. The event-hub outbox sweeper is the
    // identical delivered pattern: `LambdaInvoke` targets the function ARN
    // directly (no alias — the sweeper is a PLAIN Lambda, ADR-0012; the
    // `live` alias is a durable-functions convention that does not apply here;
    // board m-0330).
    const sweeperTarget = new LambdaInvoke(sweeperFunction);
    new scheduler.Schedule(this, 'SweeperSchedule', {
      schedule: scheduler.ScheduleExpression.rate(Duration.minutes(1)),
      target: sweeperTarget,
    });
    // The LambdaInvoke target creates a schedule-invocation role on the stack
    // (`SchedulerRoleForTarget-<hash>`) granting `lambda:InvokeFunction` on the
    // function ARN with a version/alias suffix (`:<name>:*`). The trailing `:*`
    // is how EventBridge Scheduler targets a function version — it is not an
    // over-broad grant — so acknowledge the IAM5 wildcard here (the event-hub
    // precedent).
    for (const child of this.node.children) {
      const leaf = child.node.path.split('/').pop() ?? '';
      if (leaf.startsWith('SchedulerRoleForTarget')) {
        Validations.of(child).acknowledge({
          id: 'AwsSolutions-IAM5',
          reason:
            'EventBridge Scheduler invokes the sweeper via lambda:InvokeFunction on the ' +
            'function ARN with the version/alias suffix (:<name>:*); the trailing wildcard ' +
            'is how Scheduler targets a function version, not an over-broad grant ' +
            '(aws-cdk-lib aws-scheduler-targets LambdaInvoke internal role).',
        });
      }
    }

    // ---------------------------------------------------------------- outputs
    new CfnOutput(this, 'ApiEndpoint', {
      value: inventorySyncApi.api.apiEndpoint,
      description: 'Inventory-sync HTTP API endpoint (TMF637/638/639 inventory updates)',
    });
    new CfnOutput(this, 'IntakeQueueUrl', {
      value: intakeQueue.queueUrl,
      description: 'Inventory-sync async intake queue URL (the submitter sends here)',
    });
    new CfnOutput(this, 'IntakeQueueArn', {
      value: intakeQueue.queueArn,
      description: 'Inventory-sync async intake queue ARN',
    });
    new CfnOutput(this, 'SubmitterRoleArn', {
      value: submitterRole.roleArn,
      description:
        'Inventory-sync async submitter role ARN (the queue policy grants it sqs:SendMessage only — AR-1; ' +
        'the dev test harness assumes it, change 6 imports it)',
    });
    // add-installed-base-read-and-adopt task 7.2 (design › Configuration —
    // "the adoption queue name/ARN ... follow the delivered intake-queue
    // wiring"). The adoption queue name/ARN + the adoption consumer's role ARN.
    new CfnOutput(this, 'AdoptionIntakeQueueUrl', {
      value: adoptionQueue.queueUrl,
      description: 'Inventory-sync adoption async intake queue URL (the submitter sends here)',
    });
    new CfnOutput(this, 'AdoptionIntakeQueueArn', {
      value: adoptionQueue.queueArn,
      description: 'Inventory-sync adoption async intake queue ARN',
    });
    new CfnOutput(this, 'AdoptionConsumerRoleArn', {
      value: adoptionConsumerFunction.role!.roleArn,
      description:
        'Inventory-sync adoption consumer execution role ARN (SQS consume on the adoption queue + DLQ, ' +
        'DSQL, scoped M2M secret — no VP, no idempotency, no callback secret)',
    });

    // ---------------------------------------------------------- acknowledgments
    // Documented cdk-nag suppressions (written reasons), matching the
    // product-ordering / event-hub / cpq-simulator stacks.

    // APIG4 — the API authenticates in the handler (tmf_handler with
    // auth=AuthConfig(...)), not at the gateway (design › D1). The authorizer
    // seam is deliberately unset; unauthenticated requests reach the Lambda
    // (stage-throttled 100 rps / 50 burst, T-22) and are rejected with a TMF
    // 401.
    Validations.of(inventorySyncApi).acknowledge({
      id: 'AwsSolutions-APIG4',
      reason:
        'Handler-side JWT auth (tmf_handler auth=AuthConfig) is the decided mechanism ' +
        '(design › D1); the gateway authorizer seam is deliberately unset. ' +
        'Unauthenticated requests are throttled at the stage (rateLimit 100 / burstLimit 50, ' +
        'T-22) and rejected with a TMF 401 in application code.',
    });

    // SQS4 — the DLQ is internal: only SQS's own redrive writes to it and only
    // the consumer's ESM reads from it; there is no external principal.
    // SSL-only enforcement is applied to the intake queue (the surface the
    // submitter writes to).
    Validations.of(intakeDlq).acknowledge({
      id: 'AwsSolutions-SQS4',
      reason:
        'The DLQ is internal (only SQS redrive writes to it; no external principal can ' +
        'reach it); SSL-only enforcement (aws:SecureTransport) is applied to the intake ' +
        'queue, the surface the submitter writes to (design › §6/§10).',
    });

    // SQS4 — the adoption DLQ is internal for the same reason (only SQS
    // redrive writes to it; only the adoption consumer's ESM reads from it);
    // SSL-only enforcement is applied to the adoption intake queue (the surface
    // the submitter writes to) — add-installed-base-read-and-adopt task 7.2.
    Validations.of(adoptionDlq).acknowledge({
      id: 'AwsSolutions-SQS4',
      reason:
        'The adoption DLQ is internal (only SQS redrive writes to it; no external ' +
        'principal can reach it); SSL-only enforcement (aws:SecureTransport) is applied ' +
        'to the adoption intake queue, the surface the submitter writes to ' +
        '(add-installed-base-read-and-adopt task 7.2; design › Security and IAM).',
    });

    // SMG4 — the receiver callback HMAC secret is a static placeholder (no
    // rotation target: it is not a rotatable RDS/Aurora secret, and the
    // hub/stub + API function read the value as-is). Automatic rotation is out
    // of scope for the showcase; a human sets/rotates the value via Studio or
    // the console (galaxy-aws-deploy skill).
    Validations.of(callbackHmacSecret).acknowledge({
      id: 'AwsSolutions-SMG4',
      reason:
        'The receiver callback HMAC secret is a static placeholder secret (no rotation ' +
        'target - not a rotatable RDS/Aurora secret); the hub/stub signs and the API ' +
        'function verifies the value as-is. Automatic rotation is out of scope for the ' +
        'showcase; a human sets/rotates it via Studio or the console (galaxy-aws-deploy ' +
        'skill; TM-IS-01).',
    });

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
    // IAM5 — the secret grants use a trailing wildcard (Secrets Manager ARNs
    // carry a random suffix), confined to the inventory-sync secret paths.
    const iam5Reason =
      'Secrets Manager appends a random suffix to secret ARNs, so the secret-path grants ' +
      'use a trailing wildcard; the wildcard is confined to the galaxy/dev/inventory-sync ' +
      'secret path (design › §10; TM-IS-01/04).';

    for (const fn of [
      migrationFunction,
      apiFunction,
      consumerFunction,
      adoptionConsumerFunction,
      sweeperFunction,
    ]) {
      Validations.of(fn).acknowledge({ id: 'AwsSolutions-L1', reason: l1Reason });
      if (fn.role) {
        Validations.of(fn.role).acknowledge({ id: 'AwsSolutions-IAM4', reason: iam4Reason });
      }
    }
    // IAM5 only where a wildcard grant exists (the API + consumer + adoption
    // consumer + sweeper secret grants).
    for (const fn of [apiFunction, consumerFunction, adoptionConsumerFunction, sweeperFunction]) {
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
