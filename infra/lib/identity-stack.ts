import * as path from 'node:path';
import * as cdk from 'aws-cdk-lib';
import * as cognito from 'aws-cdk-lib/aws-cognito';
import * as iam from 'aws-cdk-lib/aws-iam';
import * as cr from 'aws-cdk-lib/custom-resources';
import * as verifiedpermissions from 'aws-cdk-lib/aws-verifiedpermissions';
import { CfnOutput, Duration, RemovalPolicy, Tags, Validations } from 'aws-cdk-lib';
import { GalaxyPythonFunction } from './constructs/galaxy-python-function';
import { bundledContentHash } from './cr-trigger';
import type { Construct } from 'constructs';
import { PORTAL_ORIGIN, STUDIO_ORIGIN, webOrigins } from './web-origins';

/**
 * The identity stack (design › CDK construct design — `Galaxy-dev-Identity`):
 * Cognito user pool + PKCE client + groups + domain, the Verified Permissions
 * policy store, and the DSQL-migration + M2M-provisioning + seed custom
 * resources. Deploy order: Foundation → Identity. Within this stack the
 * migration custom resource completes **before** the seed (explicit CFN
 * dependency — review fix ICA-02): the seed inserts `identity_*` rows but
 * creates no tables.
 *
 * **The identity-access HTTP API moved out (add-notification-service task
 * 8.4; board m-2029):** the handler Lambda + HTTP API + routes + grants now
 * live in `Galaxy-dev-IdentityAccess` (`infra/lib/identity-access-stack.ts`),
 * which deploys AFTER ComponentIdentities so the notifications M2M client id
 * can join its `GALAXY_AUTH_AUDIENCE` without closing a CFN cycle. The user
 * pool, Cedar store, M2M provisioning, migrations and seeds stay here.
 */
export interface IdentityStackProps extends cdk.StackProps {
  /** DSQL cluster endpoint (Foundation) — `GALAXY_DSQL_HOST`. */
  readonly dsqlClusterEndpoint: string;
  /** DSQL cluster ARN (Foundation) — for the `dsql:DbConnect`/`DbConnectAdmin` IAM grants. */
  readonly dsqlClusterArn: string;
  /** Shared idempotency table name (Foundation) — `IDEMPOTENCY_TABLE_NAME`. */
  readonly idempotencyTableName: string;
}

/** The Cognito hosted-UI domain prefix (must be globally unique; dev value).
 * Exported for the event-hub stack, which derives the M2M token endpoint
 * (`https://<domain>.auth.<region>.amazoncognito.com/oauth2/token`) for the
 * demo publisher (add-event-hub task 6.1). */
export const USER_POOL_DOMAIN = 'galaxy-dev-users';
/** The PKCE client's demo redirect (build-stage value; the demo script matches it). */
const DEMO_CALLBACK_URL = 'https://galaxy-dev.example.com/oauth2/idpresponse';
/** The confidential M2M client name (provisioned by the custom resource). */
const M2M_CLIENT_NAME = 'galaxy-dev-m2m';
/** Galaxy secret paths (least-privilege scope for the custom resources). */
const M2M_SECRET_NAME = 'galaxy/dev/identity/m2m-client-secret';
const SEED_SECRET_PATH = 'galaxy/dev/identity/';
/** Seeded demo user emails. */
const ADMIN_EMAIL = 'admin@galaxy-dev.example';
const PM_EMAIL = 'pm@galaxy-dev.example';

export class IdentityStack extends cdk.Stack {
  /**
   * The Cognito user pool (add-event-hub task 6.1: the event-hub stack creates
   * the `eventOperator` group against this pool and derives the issuer/JWKS
   * URLs for the hub API's handler-side auth).
   */
  public readonly userPool: cognito.UserPool;
  /** The user pool id (add-event-hub: `GALAXY_AUTH_ISSUER` + group creation). */
  public readonly userPoolId: string;
  /** The user pool ARN (add-event-hub: IAM scope for the group seed). */
  public readonly userPoolArn: string;
  /**
   * The Verified Permissions policy store id (add-event-hub task 6.1: the
   * hub's Cedar policies — the seven operator actions and the D10 demo
   * publish binding — are added to THIS store, additively).
   */
  public readonly policyStoreId: string;
  /**
   * The policy store's ARN (add-event-hub: the event-hub stack grants
   * `verifiedpermissions:IsAuthorized` on THIS ARN — the same source of truth
   * the identity stack's own grant uses. Hand-building the ARN string risks a
   * region/format mismatch with what the VP IAM check actually uses, as the
   * deploy smoke found; passing `attrArn` guarantees a match).
   */
  public readonly policyStoreArn: string;
  /** The PKCE client id (add-event-hub: the hub API's `GALAXY_AUTH_AUDIENCE`). */
  public readonly webClientClientId: string;
  /**
   * The confidential M2M client id (add-event-hub: the D10 caller↔component
   * binding policy pins `Client::<this id>` to `sourceComponent == "demo"`;
   * also part of the hub API's `GALAXY_AUTH_AUDIENCE`).
   */
  public readonly m2mClientId: string;

  constructor(scope: Construct, id: string, props: IdentityStackProps) {
    super(scope, id, props);

    // One stack = one component group; the aspect checks this stack-level tag.
    Tags.of(this).add('component', 'identity');

    const region = this.region;
    const account = this.account;

    // ------------------------------------------------------------------ 5.2
    // Cognito user pool `galaxy-dev-users`.
    //
    // TM-07 acceptance (recorded here per the task): MFA is OFF and Cognito
    // Advanced Security Mode (compromised-credentials / account-takeover
    // detection) is NOT enabled — a showcase decision. The public token
    // endpoint's brute-force exposure is low with 2 seeded users on strong
    // generated passwords; compromised-credentials detection is a later
    // hardening item if within the free tier.
    const userPool = new cognito.UserPool(this, 'UserPool', {
      userPoolName: 'galaxy-dev-users',
      selfSignUpEnabled: false,
      autoVerify: { email: true },
      standardAttributes: {
        email: { required: true, mutable: false },
      },
      mfa: cognito.Mfa.OFF,
      removalPolicy: RemovalPolicy.DESTROY,
      passwordPolicy: {
        minLength: 12,
        requireLowercase: true,
        requireUppercase: true,
        requireDigits: true,
        requireSymbols: true,
      },
    });

    this.userPool = userPool;
    this.userPoolId = userPool.userPoolId;
    this.userPoolArn = userPool.userPoolArn;

    // Resource server for the M2M (client_credentials) client. The standard
    // OIDC scopes (openid/email/phone/profile) are rejected with the
    // client_credentials flow (openid is an ID-token scope; the others
    // require openid), so the confidential M2M client is granted a custom
    // scope from this resource server — the documented pattern for machine-
    // to-machine access to an API (galaxy-aws-deploy skill).
    userPool.addResourceServer('GalaxyResourceServer', {
      identifier: 'galaxy',
      userPoolResourceServerName: 'Galaxy API',
      scopes: [{ scopeName: 'read', scopeDescription: 'Read Galaxy resources' }],
    });

    // PKCE public client `galaxy-dev-web` (authorization-code grant). PKCE is
    // inherent to the authorization-code grant for a public client (no CDK
    // toggle — Cognito supports RFC 7636). Token lifetimes bound the deactivation
    // and role-removal windows (TM-03): access/ID 60 min, refresh 30 days.
    const webClient = new cognito.UserPoolClient(this, 'WebClient', {
      userPool,
      userPoolClientName: 'galaxy-dev-web',
      generateSecret: false,
      oAuth: {
        flows: { authorizationCodeGrant: true },
        scopes: [cognito.OAuthScope.OPENID, cognito.OAuthScope.EMAIL, cognito.OAuthScope.PROFILE],
        // The hosted apps send people back to their own root (add-web-hosting).
        callbackUrls: [DEMO_CALLBACK_URL, ...webOrigins(STUDIO_ORIGIN, PORTAL_ORIGIN).map((o) => `${o}/`)],
      },
      preventUserExistenceErrors: true,
      // ExplicitAuthFlows = [ALLOW_USER_PASSWORD_AUTH, ALLOW_USER_SRP_AUTH,
      // ALLOW_REFRESH_TOKEN_AUTH]. userPassword is codified here (not just
      // applied at runtime) so a future `cdk deploy` cannot wipe it: the demo
      // sign-in helper and the cloud-verification e2e (task 7.3) authenticate
      // with USER_PASSWORD_AUTH because the pool's SRP_B parameter exceeds the
      // RFC 5054 group the SDK expects (test commit 5ad4629). Keeping all three
      // flows in the template makes it the single source of truth and prevents
      // the CLI/CDK drift that left the live client without its OAuth config
      // (board m-0017 / defect test-cld-2). CDK maps userPassword ->
      // ALLOW_USER_PASSWORD_AUTH and userSrp -> ALLOW_USER_SRP_AUTH +
      // ALLOW_REFRESH_TOKEN_AUTH.
      authFlows: { userPassword: true, userSrp: true },
      supportedIdentityProviders: [cognito.UserPoolClientIdentityProvider.COGNITO],
      accessTokenValidity: Duration.minutes(60),
      idTokenValidity: Duration.minutes(60),
      refreshTokenValidity: Duration.days(30),
    });

    this.webClientClientId = webClient.userPoolClientId;

    // Seeded role set — the TMF672 `role` resource maps 1:1 to these groups.
    new cognito.UserPoolGroup(this, 'AdminGroup', {
      userPool,
      groupName: 'admin',
      description: 'Galaxy admin role (TMF672 role; maps to the adminFullAccess Cedar policy)',
    });
    new cognito.UserPoolGroup(this, 'PmGroup', {
      userPool,
      groupName: 'customerProjectManager',
      description: 'Galaxy customer project manager role (TMF672 role)',
    });
    // add-integration-hub (task 7.1; design › D11 / Migration Plan step 1):
    // the `integrationEngineer` group — additive to the delivered
    // admin + customerProjectManager set. The integration-engineer persona
    // (AGENTS.md §1.2) registers/onboards fulfillment, billing and inventory
    // systems and manages mappings. Group membership populates the
    // `cognito:groups` claim that the role-keyed Cedar policies read
    // (`principal.roles.contains("integrationEngineer")`).
    new cognito.UserPoolGroup(this, 'IntegrationEngineerGroup', {
      userPool,
      groupName: 'integrationEngineer',
      description:
        'Galaxy integration engineer role (TMF652/TMF640 system registry, mappings and onboarding; add-integration-hub)',
    });
    // add-party-account (task 8.1; design › D6): the `orderOperations` group
    // (additive; the delivered eventOperator pattern). The TMF672 `role`
    // resource maps 1:1 to these groups; the matching `identity_role` row
    // (`is_system = true`) is seeded by the OrderOperationsSeed custom
    // resource below.
    new cognito.UserPoolGroup(this, 'OrderOperationsGroup', {
      userPool,
      groupName: 'orderOperations',
      description:
        'Galaxy order-operations role (party interaction recording + fallout operations)',
    });
    // add-pm-assignment-and-checklists (task 11.1; design › D11, Security and
    // IAM › IAM; m-2971): the `programManager` and `internalReadOnly` role
    // groups — additive to the delivered admin / customerProjectManager /
    // integrationEngineer / orderOperations set, seeded through the identity
    // stack's declarative group mechanism (the delivered orderOperations /
    // integrationEngineer pattern; CloudFormation creates each group once and
    // a re-deploy is a no-op). The exact camelCase identifiers are the role
    // vocabulary the spec and the Cedar policies use — no hyphenated aliases.
    // Group membership populates the `cognito:groups` claim the role-keyed
    // policies read (`principal.roles.contains("programManager")` /
    // `"internalReadOnly"`), and the TMF672 `role` resource maps 1:1 to these
    // groups: the delivered `/role` API get-or-creates the backing group and
    // inserts the matching `identity_role` row, so both roles are manageable
    // through it without a redeploy.
    new cognito.UserPoolGroup(this, 'ProgramManagerGroup', {
      userPool,
      groupName: 'programManager',
      description:
        'Galaxy program manager role (oversight of supervised project managers; add-pm-assignment-and-checklists)',
    });
    new cognito.UserPoolGroup(this, 'InternalReadOnlyGroup', {
      userPool,
      groupName: 'internalReadOnly',
      description:
        'Galaxy internal read-only role (cross-customer read visibility, no mutations; add-pm-assignment-and-checklists)',
    });

    // Cognito prefix domain (hosted UI) — required for the token endpoint and
    // the PKCE sign-in flow. The prefix must be globally unique (dev value).
    const domain = new cognito.UserPoolDomain(this, 'Domain', {
      userPool,
      cognitoDomain: { domainPrefix: USER_POOL_DOMAIN },
    });

    // ------------------------------------------------------------------ 5.4
    // Verified Permissions policy store (L1 CfnPolicyStore + CfnPolicy; stable
    // in aws-cdk-lib 2.278.0 — no alpha module).
    //
    // BUILD-STAGE CEDAR SYNTAX VERIFICATION (design › Verified Permissions):
    //  - Action-reference form `GalaxyIdentity::Action::"readDemoCollection"`
    //    (namespace `GalaxyIdentity`, action entity type `Action`) matches the
    //    Cedar/VP convention `<namespace>::Action::<name>` and the schema below.
    //  - Set-membership `context.assignedCustomers.contains(context.targetCustomer)`
    //    is valid Cedar: the helper passes `assignedCustomers` as a JSON array
    //    (Cedar decodes JSON arrays as sets) and `targetCustomer` as a string.
    //  - Inline principal-entity attributes (`principal.roles.contains("admin")`)
    //    are valid Cedar entity-attribute access. FALLBACK (design Risk): if
    //    inline principal attributes do not resolve at deploy smoke (9.3), carry
    //    `roles` in the request context instead (`context.roles.contains("admin")`)
    //    — a one-line change in the helper plus these policy texts.
    // Validation mode is OFF for the showcase (the schema is stored for reference
    // and future STRICT enablement; policies are still enforced at decision time),
    // so a schema/policy validation mismatch cannot fail the deploy. Each Cedar
    // decision is proven at deploy smoke (9.3).
    const policyStore = new verifiedpermissions.CfnPolicyStore(this, 'PolicyStore', {
      validationSettings: { mode: 'OFF' },
      schema: { cedarJson: JSON.stringify(buildCedarSchema()) },
      deletionProtection: { mode: 'DISABLED' },
      description: 'Galaxy identity-access Cedar policy store (add-identity-access)',
    });

    this.policyStoreId = policyStore.ref;
    this.policyStoreArn = policyStore.attrArn;

    const cedarPolicies: Record<string, string> = {
      // Admin: permit everything (also makes the admin APIs + audit admin-only).
      // ICA-08: the `principal is User` guard short-circuits the roles lookup
      // for Client (M2M) principals, which have no `roles` attribute — without
      // it a Cedar evaluation error would fail every M2M decision closed (503)
      // instead of the demo's allow.
      adminFullAccess:
        'permit(principal, action, resource) when { principal is User && ' +
        'principal.roles.contains("admin") };',
      // PM: may read the demo collection (row filtering happens in the handler).
      // Same ICA-08 principal-type guard as adminFullAccess.
      pmReadDemoCollection:
        'permit(principal, action == GalaxyIdentity::Action::"readDemoCollection", resource) ' +
        'when { principal is User && principal.roles.contains("customerProjectManager") };',
      // PM: may read a demo record only when its customer is assigned (context-based,
      // Decision 4 — takes effect for the very next decision). Same ICA-08 guard.
      pmReadAssignedDemoRecord:
        'permit(principal, action == GalaxyIdentity::Action::"readDemoRecord", resource) ' +
        'when { principal is User && principal.roles.contains("customerProjectManager") ' +
        '&& context.assignedCustomers.contains(context.targetCustomer) };',
      // M2M client: may read the demo collection (demo-scope grant; row filtering
      // applies to PMs only — recorded for the security reviewer).
      m2mReadDemoCollection:
        'permit(principal is Client, action == GalaxyIdentity::Action::"readDemoCollection", resource);',
      // add-integration-hub (task 7.1; design › D11 / §8.1, threat-model F-01):
      // the integrationEngineer blanket on the four integration-hub management
      // actions — commands (`manageIntegrationSystem`, `manageMapping`) AND
      // reads (`viewIntegrationSystem`, `viewMapping`). `admin` is covered by
      // the delivered `adminFullAccess` blanket permit above. The read actions
      // are deliberately NOT granted to `customerProjectManager` (F-01): the
      // registry exposes internal system topology, so a role-based read gate is
      // the precise instrument (the audience-restriction alternative was
      // rejected — invoke/poll share the API). Same ICA-08 principal-type guard
      // as the other role-keyed policies.
      integrationEngineerIntegrationHubAccess:
        'permit(principal, action in [\n' +
        '    GalaxyIdentity::Action::"manageIntegrationSystem",\n' +
        '    GalaxyIdentity::Action::"manageMapping",\n' +
        '    GalaxyIdentity::Action::"viewIntegrationSystem",\n' +
        '    GalaxyIdentity::Action::"viewMapping"\n' +
        '  ], resource)\n' +
        '  when { principal is User && principal.roles.contains("integrationEngineer") };',
      // add-capability-registry (task 1.7; design › §10.2, D8 / threat-model
      // V-2): the two additive integrationEngineer role policies for capability
      // routing. `manageCapabilityRouting` covers capability/adapter/route
      // mutations; `capabilityRoutingRead` covers the config reads and the
      // resolution query. User principals only (ICA-08 `principal is User`
      // guard so a Client never evaluates `principal.roles`); `admin` rides the
      // delivered `adminFullAccess` blanket and `customerProjectManager` holds
      // neither (implicit deny → 403, fail closed). The named-`Client` policy
      // for orchestration's M2M `resolveCapability` call lives in the
      // IntegrationHub stack (it pins the ComponentIdentities-issued client
      // id, so a reference here would close a CFN cycle — board m-1143).
      capabilityRoutingManage:
        'permit(principal, action == GalaxyIdentity::Action::"manageCapabilityRouting", resource)\n' +
        '  when { principal is User && principal.roles.contains("integrationEngineer") };',
      capabilityRoutingRead:
        'permit(principal, action in [\n' +
        '    GalaxyIdentity::Action::"viewCapabilityRouting",\n' +
        '    GalaxyIdentity::Action::"resolveCapability"\n' +
        '  ], resource)\n' +
        '  when { principal is User && principal.roles.contains("integrationEngineer") };',
      // add-model-registry (task 6.1; design › §10, D11/R3): the
      // any-authenticated read/resolution permit — profile/binding reads +
      // resolution for ANY authenticated User or Client (the narrowing
      // option — role- or client-pinned — was recorded not taken). The four
      // admin actions (manageModelProfile, manageAgentModelBinding,
      // testModelProfile, readModelRegistryAudit) get NO permit here: they
      // ride the delivered adminFullAccess blanket (admin users only); a
      // non-admin user and every Client principal deny → 403, fail closed.
      // The model-registry PUBLISH binding is NOT here: it pins the
      // ComponentIdentities-issued client id, and Identity deploys BEFORE
      // ComponentIdentities (a reference would close a CFN cycle) — it lives
      // in the Galaxy-dev-ModelRegistry stack (the delivered
      // productOrderingPublishBinding / partyAccountPublishBinding pattern).
      modelRegistryRead:
        'permit(principal, action == GalaxyIdentity::Action::"readModelRegistry", resource);',
      // add-orchestration (task 7.1; design › D14 / Migration Plan 2,
      // m-1129 / TM-ORCH-01): the orchestration command grant —
      // `orchestrationCommand` for the orderOperations role (admin rides the
      // delivered adminFullAccess blanket). Fail closed: no other principal
      // is granted the action (VP outage → 503, never access; unauthorized →
      // 403 TMF-shaped, no state change). Same ICA-08 principal-type guard
      // as the other role-keyed policies. The client-id-pinned policies
      // (registerHub, the publish binding, the named-Client report grants —
      // TM-ORCH-05) live in the Galaxy-dev-Orchestration stack, NOT here:
      // they interpolate the orchestration M2M client id, which
      // ComponentIdentities provisions AFTER Identity — a reference here
      // would close a CFN cycle (board m-1143; the delivered
      // serviceOrderingCommand / serviceOrderingRegisterHub /
      // serviceOrderingPublishBinding precedent).
      orchestrationCommandAccess:
        'permit(principal, action == GalaxyIdentity::Action::"orchestrationCommand", resource) ' +
        'when { principal is User && principal.roles.contains("orderOperations") };',
      // add-orchestration (task 7.1; design › D14, m-1129 / TM-ORCH-01): the
      // orchestration READ grant — `viewOrchestrationData` for
      // order-operations + internal (integrationEngineer); admin rides the
      // delivered blanket. customerProjectManager is DELIBERATELY ABSENT (a
      // PM sees only assigned customers via the project-management
      // projections — orchestration plans carry no customer row key). Fail
      // closed exactly like the command grant.
      orchestrationReadAccess:
        'permit(principal, action == GalaxyIdentity::Action::"viewOrchestrationData", resource) ' +
        'when { principal is User && (principal.roles.contains("orderOperations") ' +
        '|| principal.roles.contains("integrationEngineer")) };',
      // add-notification-service (task 8.2; design › Security and IAM): the
      // notification-operations grant — `operateNotifications` for the
      // order-operations role (admin rides the delivered adminFullAccess
      // blanket). `manageNotificationRules` is admin-ONLY and gets NO explicit
      // policy here (the delivered admin-only precedent — e.g. manageModelProfile:
      // admins traverse the blanket, no other principal is granted the action).
      // Fail closed: no other principal is granted the action (VP outage → 503,
      // never access; unauthorized → 403 TMF-shaped, no state change). Same
      // ICA-08 principal-type guard as the other role-keyed policies. The
      // client-id-pinned M2M read grants (notificationsIdentityRead /
      // notificationsProjectRead) live in the Galaxy-dev-Notifications stack,
      // NOT here: they interpolate the ComponentIdentities client id, which
      // ComponentIdentities provisions AFTER Identity — a reference here would
      // close a CFN cycle (board m-1143).
      operateNotificationsAccess:
        'permit(principal, action == GalaxyIdentity::Action::"operateNotifications", resource) ' +
        'when { principal is User && principal.roles.contains("orderOperations") };',
      // add-entity-audit-trail (task 7.1; design › Security and IAM,
      // m-1555 item 1 / m-1662): the product-order audit-history READ grant
      // — `viewProductOrderData` for order-operations + internal
      // (integrationEngineer); admin rides the delivered adminFullAccess
      // blanket. The action gates ONLY the new `GET /auditRecord` history
      // read — order retrieval stays auth-only (the delivered D12 read
      // posture, unchanged; no existing permit is touched). M2M clients are
      // DELIBERATELY NOT granted it (no M2M audit-read consumer exists —
      // the reference schema registers Client for forward compatibility,
      // but no permit covers it: implicit deny → 403, fail closed). Same
      // ICA-08 principal-type guard as the other role-keyed policies.
      productOrderAuditReadAccess:
        'permit(principal, action == GalaxyIdentity::Action::"viewProductOrderData", resource) ' +
        'when { principal is User && (principal.roles.contains("orderOperations") ' +
        '|| principal.roles.contains("integrationEngineer")) };',
      // add-four-date-model (task 5.1; ADR-0041, design › Detailed design —
      // Cedar setProductOrderCommitmentDate): the dedicated least-privilege
      // action for setting a ProductOrder's `expectedCompletionDate` (the firm
      // order commitment). orderOperations holds it; admins ride the delivered
      // adminFullAccess blanket: `principal is User && principal.roles.contains
      // ("admin")`. No other role and no Client principal is granted it
      // (implicit deny → 403, fail closed). The PATCH handler decides this
      // action when `expectedCompletionDate` is present and ALSO
      // manageProductOrder when any other patchable field (or a non-object
      // body) is present — a mixed patch needs both; `requestedCompletionDate`
      // stays under manageProductOrder. Same ICA-08 principal-type guard as
      // the other role-keyed policies.
      setProductOrderCommitmentDateAccess:
        'permit(principal, action == GalaxyIdentity::Action::"setProductOrderCommitmentDate", resource) ' +
        'when { principal is User && principal.roles.contains("orderOperations") };',
      // scope-order-reads-to-assigned-customers (task 5.1; ADR-0050, design ›
      // Security and IAM › Cedar / five additive permits): the order-read
      // rule for both product-ordering and service-ordering, defined once in
      // the identity policy store. Every User permit carries the ICA-08
      // `principal is User` guard (`principal.roles` is never evaluated for a
      // Client); `orderReadClient` is the only Client principal and carries no
      // role attribute access. Additive: no existing permit (including
      // productOrderAuditReadAccess and adminFullAccess) is changed.
      orderReadUnrestricted:
        'permit(principal, action in [\n' +
        '    GalaxyIdentity::Action::"readProductOrderData",\n' +
        '    GalaxyIdentity::Action::"readServiceOrderData"\n' +
        '  ], resource)\n' +
        '  when { principal is User && (principal.roles.contains("admin") ' +
        '|| principal.roles.contains("orderOperations") ' +
        '|| principal.roles.contains("integrationEngineer") ' +
        '|| principal.roles.contains("internalReadOnly") ' +
        '|| (!principal.roles.contains("customerProjectManager") ' +
        '&& !principal.roles.contains("programManager"))) };',
      orderReadScopedCollections:
        'permit(principal, action in [\n' +
        '    GalaxyIdentity::Action::"readProductOrderData",\n' +
        '    GalaxyIdentity::Action::"readServiceOrderData"\n' +
        '  ], resource)\n' +
        '  when { principal is User ' +
        '&& (resource is ProductOrderCollection || resource is ServiceOrderCollection) ' +
        '&& (principal.roles.contains("customerProjectManager") ' +
        '|| principal.roles.contains("programManager")) ' +
        '&& !principal.roles.contains("admin") ' +
        '&& !principal.roles.contains("orderOperations") ' +
        '&& !principal.roles.contains("integrationEngineer") ' +
        '&& !principal.roles.contains("internalReadOnly") };',
      orderReadScopedProductOrderRecord:
        'permit(principal, action == GalaxyIdentity::Action::"readProductOrderData", resource)\n' +
        '  when { principal is User && resource is ProductOrder ' +
        '&& (principal.roles.contains("customerProjectManager") ' +
        '|| principal.roles.contains("programManager")) ' +
        '&& !principal.roles.contains("admin") ' +
        '&& !principal.roles.contains("orderOperations") ' +
        '&& !principal.roles.contains("integrationEngineer") ' +
        '&& !principal.roles.contains("internalReadOnly") ' +
        '&& context has targetCustomers ' +
        '&& context.assignedCustomers.containsAny(context.targetCustomers) };',
      orderReadScopedServiceOrderRecord:
        'permit(principal, action == GalaxyIdentity::Action::"readServiceOrderData", resource)\n' +
        '  when { principal is User ' +
        '&& (resource is ServiceOrder || resource is ServiceOrderDecomposition) ' +
        '&& (principal.roles.contains("customerProjectManager") ' +
        '|| principal.roles.contains("programManager")) ' +
        '&& !principal.roles.contains("admin") ' +
        '&& !principal.roles.contains("orderOperations") ' +
        '&& !principal.roles.contains("integrationEngineer") ' +
        '&& !principal.roles.contains("internalReadOnly") ' +
        '&& context has targetCustomers ' +
        '&& context.assignedCustomers.containsAny(context.targetCustomers) };',
      orderReadClient:
        'permit(principal is Client, action in [\n' +
        '    GalaxyIdentity::Action::"readProductOrderData",\n' +
        '    GalaxyIdentity::Action::"readServiceOrderData"\n' +
        '  ], resource);',
      // add-user-groups (task 5.1; design › Security and IAM › Cedar schema and
      // policies, ADR-0051, threat-model S-2/E-1/E-2/E-3/E-7/E-8): the five
      // additive user-group permits. Every one guards `principal is User`
      // (ICA-08; an M2M Client token has no permit for any new group action →
      // implicit deny → 403, fail closed), none mentions `principal.roles` and
      // no delivered permit is changed. `manageUserGroup` has NO explicit
      // permit: the platform admin passes the unchanged adminFullAccess blanket
      // and a non-admin/group admin gets implicit deny. The set predicate for
      // "administers at least one group" is Cedar's `!set.isEmpty()` (Cedar 4;
      // Verified Permissions runs Cedar 4.5) guarded by
      // `context has administeredGroups`. DOCUMENTED FALLBACK if the deployed
      // engine rejects `.isEmpty()`: replace `!context.administeredGroups.isEmpty()`
      // with `context.administeredGroups.containsAny(context.administeredGroups)`
      // (semantically identical: true iff the set is non-empty; already used by
      // the delivered order-read permits) — a policy-text change only, no
      // policy-shape or spec change. Validation stays OFF (reference schema).
      groupAdminManageMembership:
        'permit(principal is User, action == GalaxyIdentity::Action::"manageGroupMembership", resource)\n' +
        '  when { context has targetGroup && context has administeredGroups &&\n' +
        '         context.administeredGroups.contains(context.targetGroup) };',
      groupAdminReadUserGroupCollection:
        'permit(principal is User, action == GalaxyIdentity::Action::"readUserGroup", resource)\n' +
        '  when { resource is UserGroupCollection && context has administeredGroups &&\n' +
        '         !context.administeredGroups.isEmpty() };',
      groupAdminReadUserGroup:
        'permit(principal is User, action == GalaxyIdentity::Action::"readUserGroup", resource)\n' +
        '  when { resource is UserGroup && context has targetGroup && context has administeredGroups &&\n' +
        '         context.administeredGroups.contains(context.targetGroup) };',
      groupAdminSearchDirectoryUsers:
        'permit(principal is User, action == GalaxyIdentity::Action::"searchDirectoryUsers", resource)\n' +
        '  when { resource is UserDirectory && context has administeredGroups &&\n' +
        '         !context.administeredGroups.isEmpty() };',
      userGroupAuthorityRead:
        'permit(principal is User, action == GalaxyIdentity::Action::"readUserGroupAuthority", resource);',
    };
    for (const [name, statement] of Object.entries(cedarPolicies)) {
      new verifiedpermissions.CfnPolicy(this, name, {
        policyStoreId: policyStore.ref,
        // ICA deploy fix: the Verified Permissions API requires the policy name
        // to carry the `name/` prefix ("Name must start with 'name/' prefix").
        // The CDK construct id stays the bare key; only the VP `name` is prefixed.
        name: `name/${name}`,
        definition: { static: { statement } },
      });
    }

    // ------------------------------------------------------------------ 5.3
    // M2M-provisioning custom resource: get-or-create the confidential
    // `galaxy-dev-m2m` client and write its ClientSecret straight to Secrets
    // Manager, returning ONLY the client id to CloudFormation (TM-06: the secret
    // never enters CFN state, outputs, logs or responses).
    const m2mFunction = new GalaxyPythonFunction(this, 'M2MProvisionerFunction', {
      component: 'identity',
      entry: path.join(__dirname, '..', 'lambda', 'm2m-provisioner'),
      handler: 'galaxy_m2m_provisioner.handler.lambda_handler',
      description: 'Galaxy M2M client provisioning custom resource (add-identity-access)',
      timeout: Duration.minutes(2),
      policyStatements: [
        new iam.PolicyStatement({
          actions: [
            'cognito-idp:CreateUserPoolClient',
            'cognito-idp:DescribeUserPoolClient',
            'cognito-idp:ListUserPoolClients',
          ],
          resources: [userPool.userPoolArn],
        }),
        new iam.PolicyStatement({
          actions: [
            'secretsmanager:CreateSecret',
            'secretsmanager:PutSecretValue',
            'secretsmanager:DescribeSecret',
          ],
          resources: [`arn:aws:secretsmanager:${region}:${account}:secret:${M2M_SECRET_NAME}*`],
        }),
      ],
    });
    const m2mProvider = new cr.Provider(this, 'M2MProvider', {
      onEventHandler: m2mFunction,
    });
    const m2mClient = new cdk.CustomResource(this, 'M2MClient', {
      serviceToken: m2mProvider.serviceToken,
      resourceType: 'Custom::GalaxyM2MClient',
      properties: {
        UserPoolId: userPool.userPoolId,
        ClientName: M2M_CLIENT_NAME,
        SecretName: M2M_SECRET_NAME,
      },
    });

    this.m2mClientId = m2mClient.getAttString('ClientId');

    // ------------------------------------------------------------------ 5.6a
    // DSQL migration custom resource (review fix ICA-02): applies the bundled
    // `identity_*` migrations (byte-identical copies of
    // `services/identity-access/migrations/`, proven by a unit test) to the
    // shared DSQL cluster. The seed below inserts `identity_*` rows but creates
    // no tables, so the seed custom resource carries an explicit CFN dependency
    // on this one: a fresh cluster always gets its tables before the seed runs.
    // Idempotent — already-applied versions are skipped (`schema_migrations`
    // ledger), so re-deploys are no-ops. The runner mirrors
    // `galaxy_common.db.migrate`'s semantics without importing py-common, so
    // the deploy path never rides on a concurrently edited library.
    const migrationFunction = new GalaxyPythonFunction(this, 'MigrationFunction', {
      component: 'identity',
      entry: path.join(__dirname, '..', 'lambda', 'migrations'),
      handler: 'galaxy_migrations.handler.lambda_handler',
      description: 'Galaxy DSQL migration custom resource (add-identity-access)',
      timeout: Duration.minutes(5),
      environment: {
        GALAXY_DSQL_HOST: props.dsqlClusterEndpoint,
        GALAXY_DSQL_REGION: region,
        // ICA-12 (deploy preflight): a fresh DSQL cluster only has the `admin`
        // database role; a custom `galaxy` role would need a CREATE ROLE +
        // `AWS IAM GRANT` bootstrap that no stack performs. Switched to `admin`
        // (granted `dsql:DbConnectAdmin` below) so the data path works on first
        // deploy. Full rationale in factory/deploy-report.md.
        GALAXY_DSQL_USER: 'admin',
      },
      policyStatements: [
        new iam.PolicyStatement({
          // ICA-12: `admin` role requires DbConnectAdmin; DbConnect kept as the
          // baseline connect grant (both scoped to this cluster).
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
      resourceType: 'Custom::GalaxyMigrations',
      // Content trigger (board m-2078): the hash of the bundled migration set
      // (the Lambda's shipped `src/`). CFN re-invokes a custom resource only on
      // a PROPERTY change, never on a Lambda-code-only update, so without this
      // the CR would not re-run when a change bundles new migrations into the
      // existing stack. The handler is idempotent (`schema_migrations` ledger).
      properties: { contentHash: bundledContentHash(migrationFunction.entry) },
    });

    // ------------------------------------------------------------------ 5.6
    // Seed custom resource: idempotent get-or-create of the groups, admin + PM
    // users (generated passwords → Secrets Manager, group membership for the
    // `cognito:groups` claim, activated for direct sign-in, status mirrored in
    // DSQL), customers A and B, demo records for both, and the PM→customer-A
    // assignment.
    const seedFunction = new GalaxyPythonFunction(this, 'SeedFunction', {
      component: 'identity',
      entry: path.join(__dirname, '..', 'lambda', 'seed'),
      handler: 'galaxy_seed.handler.lambda_handler',
      description: 'Galaxy seed custom resource (add-identity-access)',
      timeout: Duration.minutes(5),
      environment: {
        GALAXY_DSQL_HOST: props.dsqlClusterEndpoint,
        GALAXY_DSQL_REGION: region,
        // ICA-12: connects as the `admin` DSQL role (full rationale at
        // MigrationFunction above).
        GALAXY_DSQL_USER: 'admin',
      },
      policyStatements: [
        new iam.PolicyStatement({
          actions: [
            'cognito-idp:ListGroups',
            'cognito-idp:CreateGroup',
            'cognito-idp:AdminGetUser',
            'cognito-idp:AdminCreateUser',
            // ICA-01: group membership — without `cognito:groups` in the token
            // every role-keyed Cedar policy denies (AdminAddUserToGroup is
            // idempotent: re-adding an existing member is a no-op success).
            'cognito-idp:AdminAddUserToGroup',
            // ICA-01: activation — AdminCreateUser with a temporary password
            // leaves the user FORCE_CHANGE_PASSWORD; AdminSetUserPassword with
            // Permanent=true moves the user to CONFIRMED for direct sign-in
            // (sequence verified against the AdminSetUserPassword API docs).
            'cognito-idp:AdminSetUserPassword',
          ],
          resources: [userPool.userPoolArn],
        }),
        new iam.PolicyStatement({
          actions: [
            'secretsmanager:CreateSecret',
            'secretsmanager:PutSecretValue',
            'secretsmanager:DescribeSecret',
            // ICA-01: on a re-run the seed reads a seeded user's password back
            // from Secrets Manager to complete activation when the user is not
            // yet CONFIRMED (the password is never logged or returned).
            'secretsmanager:GetSecretValue',
          ],
          resources: [`arn:aws:secretsmanager:${region}:${account}:secret:${SEED_SECRET_PATH}*`],
        }),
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
      resourceType: 'Custom::GalaxySeed',
      properties: {
        // Content trigger (board m-2078): re-invokes the idempotent seed when the
        // bundled seed set changes — CFN only re-invokes a custom resource on a
        // PROPERTY change, never on a Lambda-code-only update.
        contentHash: bundledContentHash(seedFunction.entry),
        UserPoolId: userPool.userPoolId,
        AdminEmail: ADMIN_EMAIL,
        PmEmail: PM_EMAIL,
      },
    });
    // ICA-02: the seed inserts `identity_*` rows; the tables are created by the
    // migration custom resource. The CFN dependency orders them: migrations
    // complete before the seed starts (fresh cluster → migrations → seed).
    seedResource.node.addDependency(migrationResource);

    // -------------------------------------------------- orderOperations seed (CR)
    // add-party-account (task 8.1; design › D6): idempotent seed of the
    // `orderOperations` system role row (`identity_role`, `is_system = true`)
    // — the delivered eventOperator pattern (add-event-hub task 6.1). The
    // Cognito group is created declaratively above; this custom resource only
    // seeds the DSQL row (DML — the migration custom resource runs DDL only).
    // Depends on the migrations (the `identity_role` table comes from the
    // Identity stack's migrations, created above).
    const orderOpsSeedFunction = new GalaxyPythonFunction(this, 'OrderOperationsSeedFunction', {
      component: 'identity',
      entry: path.join(__dirname, '..', 'lambda', 'order-operations-seed'),
      handler: 'galaxy_order_operations_seed.handler.lambda_handler',
      description: 'Galaxy order-operations seed custom resource (add-party-account)',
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
    const orderOpsSeedProvider = new cr.Provider(this, 'OrderOperationsSeedProvider', {
      onEventHandler: orderOpsSeedFunction,
    });
    const orderOpsSeedResource = new cdk.CustomResource(this, 'OrderOperationsSeed', {
      serviceToken: orderOpsSeedProvider.serviceToken,
      resourceType: 'Custom::GalaxyOrderOperationsSeed',
      // Content trigger (board m-2078): re-invokes the idempotent seed when the
      // bundled seed set changes (see the Migrations CR above).
      properties: { contentHash: bundledContentHash(orderOpsSeedFunction.entry) },
    });
    orderOpsSeedResource.node.addDependency(migrationResource);

    // ------------------------------------------------------------------ 5.5
    // MOVED (add-notification-service task 8.4; board m-2029): the
    // identity-access HTTP API (handler Lambda + routes + grants) now lives
    // in `Galaxy-dev-IdentityAccess` (infra/lib/identity-access-stack.ts),
    // which deploys AFTER ComponentIdentities so the notifications M2M
    // client id can join its `GALAXY_AUTH_AUDIENCE` without closing a CFN
    // cycle. The user pool, Cedar store, M2M provisioning, migrations and
    // seeds stay in this stack.

    // ---------------------------------------------------------------- outputs
    // (The IdentityApiUrl output moved to Galaxy-dev-IdentityAccess —
    // add-notification-service task 8.4; board m-2029.)
    new CfnOutput(this, 'UserPoolId', { value: userPool.userPoolId });
    new CfnOutput(this, 'UserPoolClientId', { value: webClient.userPoolClientId });
    new CfnOutput(this, 'UserPoolDomain', { value: domain.domainName });
    new CfnOutput(this, 'PolicyStoreId', { value: policyStore.ref });
    // The M2M client id is not a secret (the secret lives only in Secrets
    // Manager); the client id is safe to output for the demo/smoke tooling.
    new CfnOutput(this, 'M2MClientId', { value: m2mClient.getAttString('ClientId') });

    // ---------------------------------------------------------- acknowledgments
    // Documented cdk-nag suppressions (written reasons). Every finding here is
    // either a by-design choice for this showcase change (recorded in the design
    // / threat model) or a CDK custom-resources framework internal that Galaxy
    // does not control. See factory/build-notes.md.

    // (The APIG4 acknowledgment moved with the API to
    // Galaxy-dev-IdentityAccess — add-notification-service task 8.4.)

    // COG2 / COG8 — MFA off and no Advanced Security Mode (plus tier): the TM-07
    // acceptance recorded on the user pool (showcase; 2 seeded users on strong
    // generated passwords; compromised-credentials detection is later hardening).
    Validations.of(userPool).acknowledge({
      id: 'AwsSolutions-COG2',
      reason:
        'MFA is off for the showcase (TM-07 acceptance, recorded on the user pool); the ' +
        'public token endpoint brute-force exposure is low with 2 seeded users on strong ' +
        'generated passwords.',
    });
    Validations.of(userPool).acknowledge({
      id: 'AwsSolutions-COG8',
      reason:
        'Cognito Advanced Security Mode (plus tier) is not enabled for the showcase ' +
        '(TM-07); compromised-credentials detection is a later hardening item if within ' +
        'the free tier.',
    });

    // L1 — Galaxy standardizes on Python 3.13 (AGENTS.md §5); AwsSolutions-L1
    // compares against the latest runtime known to aws-cdk-lib 2.278 (python3.15),
    // which Galaxy does not target.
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
    // IAM5 — Secrets Manager secret ARNs carry a random suffix, so the secret-path
    // grants must use a trailing wildcard; the wildcard is confined to the galaxy
    // secret paths (design › Security and IAM).
    const iam5Reason =
      'Secrets Manager appends a random suffix to secret ARNs, so the secret-path grants ' +
      'use a trailing wildcard; the wildcard is confined to the galaxy/dev/identity secret ' +
      'paths (design › Security and IAM).';

    for (const fn of [
      migrationFunction,
      m2mFunction,
      seedFunction,
      orderOpsSeedFunction,
    ]) {
      Validations.of(fn).acknowledge({ id: 'AwsSolutions-L1', reason: l1Reason });
      if (fn.role) {
        Validations.of(fn.role).acknowledge({ id: 'AwsSolutions-IAM4', reason: iam4Reason });
        Validations.of(fn.role).acknowledge({ id: 'AwsSolutions-IAM5', reason: iam5Reason });
      }
    }

    // The CDK custom-resources Provider framework Lambdas (framework-onEvent) and
    // their ServiceRoles are CDK internals Galaxy does not control: the framework
    // runtime (L1), its AWS-managed policy (IAM4), and its invoke/response policy
    // wildcards (IAM5) are all set by aws-cdk-lib's custom-resources module.
    const frameworkReason =
      'CDK custom-resources Provider framework internal (aws-cdk-lib): the framework ' +
      'Lambda runtime, its AWS-managed ServiceRole policy, and its invoke/CloudFormation-' +
      'response policy are set by aws-cdk-lib, not by Galaxy.';
    for (const provider of [m2mProvider, migrationProvider, seedProvider, orderOpsSeedProvider]) {
      Validations.of(provider).acknowledge({ id: 'AwsSolutions-L1', reason: frameworkReason });
      Validations.of(provider).acknowledge({ id: 'AwsSolutions-IAM4', reason: frameworkReason });
      Validations.of(provider).acknowledge({ id: 'AwsSolutions-IAM5', reason: frameworkReason });
    }
  }
}

/**
 * The Cedar schema (design › Verified Permissions) converted to the Verified
 * Permissions JSON schema format (namespace `GalaxyIdentity`). Validation mode
 * is OFF, so this is stored for reference and future STRICT enablement; the
 * exact shape is re-verified at deploy smoke (9.3).
 */
function buildCedarSchema(): Record<string, unknown> {
  const entityType = (attributes: Record<string, unknown> = {}) => ({
    shape: { type: 'Record', attributes },
  });
  return {
    GalaxyIdentity: {
      actions: {
        readDemoCollection: {
          appliesTo: { principalTypes: ['User', 'Client'], resourceTypes: ['DemoCollection'] },
        },
        readDemoRecord: {
          appliesTo: { principalTypes: ['User', 'Client'], resourceTypes: ['DemoRecord'] },
        },
        // **add-notification-service (task 8.2):** principalTypes gains
        // 'Client' — the identity-access READ paths (user/userRole/role/
        // customerAssignment) are gated by `manageIdentity` (the delivered
        // read handlers authorize it), and the notifications M2M client reads
        // them, pinned by the Notifications stack's `notificationsIdentityRead`
        // named-Client permit (board m-1143: the permit lives there, not here).
        // Reference-only (validation is OFF).
        manageIdentity: {
          appliesTo: { principalTypes: ['User', 'Client'], resourceTypes: ['IdentityResource'] },
        },
        readAudit: {
          appliesTo: { principalTypes: ['User'], resourceTypes: ['AuditEntry'] },
        },
        // add-event-hub (design › Security and IAM — "the reference schema
        // gains the seven actions under GalaxyIdentity.actions"; validation
        // stays OFF so this is reference-only). The seven operator actions of
        // the eventOperator policy, plus `publishEvent` — the action the D10
        // caller↔component binding policy references (the design's "seven"
        // counts the operator actions; publishEvent is required by the demo
        // M2M binding policy and is added here so the reference schema matches
        // every policy in the store).
        registerHub: {
          appliesTo: { principalTypes: ['User'], resourceTypes: ['Hub'] },
        },
        listHub: {
          appliesTo: { principalTypes: ['User'], resourceTypes: ['Hub'] },
        },
        retrieveHub: {
          appliesTo: { principalTypes: ['User'], resourceTypes: ['Hub'] },
        },
        unregisterHub: {
          appliesTo: { principalTypes: ['User'], resourceTypes: ['Hub'] },
        },
        listDeadLetter: {
          appliesTo: { principalTypes: ['User'], resourceTypes: ['DeadLetterMessage'] },
        },
        retrieveDeadLetter: {
          appliesTo: { principalTypes: ['User'], resourceTypes: ['DeadLetterMessage'] },
        },
        redriveDeadLetter: {
          appliesTo: { principalTypes: ['User'], resourceTypes: ['DeadLetterMessage'] },
        },
        publishEvent: {
          appliesTo: { principalTypes: ['Client'], resourceTypes: ['EventEnvelope'] },
        },
        // add-service-catalog (TM-SC-5): the service-catalog mutation action
        // (serviceDesigner / admin). Reference-only (validation is OFF);
        // `manageProductSpecification` is likewise not registered here — the
        // product-catalog change did not add it (noted in the handoff).
        manageServiceCatalog: {
          appliesTo: { principalTypes: ['User'], resourceTypes: ['ServiceCatalogResource'] },
        },
        // add-product-ordering (task 7.1; design › §5, TM-SC-5 pattern): the
        // product-order intake action. The CPQ simulator's M2M client is
        // granted it by the ProductOrdering stack's `orderIntakeProductOrder`
        // policy (client-id-pinned — an external-system identity, deliberately
        // NOT a user role); admins traverse the delivered blanket permit.
        // Both principal kinds apply, hence ['User', 'Client']. The resource
        // type matches the delivered service's `resource="ProductOrder"`
        // (services/product-ordering orders.py `_MANAGE_RESOURCE`).
        // Reference-only (validation is OFF).
        manageProductOrder: {
          appliesTo: { principalTypes: ['User', 'Client'], resourceTypes: ['ProductOrder'] },
        },
        // add-intake-routing-and-agreement (task 7.1; design › Security and
        // IAM): the intake-rule configuration action. User principals ONLY —
        // granted to the catalogManager role by the ProductOrdering stack's
        // `catalogManagerManageIntakeRules` permit (the
        // catalogManagerManageProductSpecification pattern) and to admins via
        // the delivered adminFullAccess blanket; a customer-project-manager
        // gets no permit → implicit deny → 403 (fail closed). Rule READS are
        // auth-only (no action). Reference-only (validation is OFF); the
        // resource types match the design's appliesTo (IntakeRoutingRule,
        // ContractedValueValidationRule).
        manageIntakeRules: {
          appliesTo: {
            principalTypes: ['User'],
            resourceTypes: ['IntakeRoutingRule', 'ContractedValueValidationRule'],
          },
        },
        // add-integration-hub (task 7.1; design › D11 / §8.1, threat-model F-01):
        // the four integration-hub management actions. `manageIntegrationSystem`
        // (registry CRUD, mode switch, OpenAPI upload, test call) and
        // `manageMapping` (mapping CRUD + activation) are the command actions;
        // `viewIntegrationSystem` (registry entries, version history, uploaded
        // OpenAPI descriptions) and `viewMapping` are the READ actions — granted
        // to integrationEngineer + admin and deliberately NOT to
        // customerProjectManager (F-01: the registry exposes internal system
        // topology — endpoints, auth config, secret ARNs, operation paths — so
        // auth-only reads would be reconnaissance for an external persona).
        // User principals only (the seam/invoke path is M2M-gated by the
        // `hub_caller` registry, not Cedar). Reference-only (validation OFF);
        // the resource types match the router's Cedar `resource=` strings.
        manageIntegrationSystem: {
          appliesTo: { principalTypes: ['User'], resourceTypes: ['IntegrationSystem'] },
        },
        manageMapping: {
          appliesTo: { principalTypes: ['User'], resourceTypes: ['Mapping'] },
        },
        viewIntegrationSystem: {
          appliesTo: { principalTypes: ['User'], resourceTypes: ['IntegrationSystem'] },
        },
        viewMapping: {
          appliesTo: { principalTypes: ['User'], resourceTypes: ['Mapping'] },
        },
        // add-service-ordering (task 7.1; design › §5, TM-SC-5 pattern): the
        // service-order mutation action. The service-ordering M2M client is
        // granted it by the ServiceOrdering stack's `serviceOrderingCommand`
        // policy (client-id-pinned); admins traverse the delivered blanket
        // permit. Both principal kinds apply, hence ['User', 'Client']. The
        // resource type matches the delivered service's `resource="ServiceOrder"`
        // (design › §5). Reference-only (validation is OFF).
        manageServiceOrder: {
          appliesTo: { principalTypes: ['User', 'Client'], resourceTypes: ['ServiceOrder'] },
        },
        // add-party-account (task 8.1; design › §6): the party-data read
        // action. Both principal kinds apply — users (PMs via the
        // partyReadCollection / partyReadAssignedRecord permits, admins via
        // the delivered blanket permit) AND the product-ordering M2M client
        // (the named-Client permit `name/partyResolveReferenceClient` —
        // TM-PA-01: resolveReferenceByExternalId is per-item
        // readPartyData-gated, and adminFullAccess requires `principal is
        // User` so it does not cover M2M). Reference-only (validation is
        // OFF). Resource types match the delivered service's
        // `resource="PartyCollection"` / `"PartyRecord"` decisions.
        readPartyData: {
          appliesTo: { principalTypes: ['User', 'Client'], resourceTypes: ['PartyCollection', 'PartyRecord'] },
        },
        // add-party-account (task 8.1; design › §6): interaction recording —
        // order-operations (admin traverses the delivered blanket permit).
        // User principals only (the async queue path runs no Cedar step —
        // the queue policy is the authorization boundary, T-12).
        recordPartyInteraction: {
          appliesTo: { principalTypes: ['User'], resourceTypes: ['PartyInteraction'] },
        },
        // add-party-account (task 8.1; design › §6): sync trigger — admin
        // only (the partyTriggerReferenceSync policy is the only grant).
        triggerReferenceSync: {
          appliesTo: { principalTypes: ['User'], resourceTypes: ['PartyReferenceSync'] },
        },
        // add-inventory-sync (task 8.1; design › §5, TM-SC-5 pattern): the
        // inventory-update lifecycle action. Granted to the order-operations
        // role AND the pinned submitter system client(s) (the
        // inventorySubmitUpdate policy), hence ['User', 'Client']. The
        // resource type matches the delivered service's
        // `resource="InventoryUpdate"` (design › §5 authorize() call).
        // Reference-only (validation is OFF).
        submitInventoryUpdate: {
          appliesTo: { principalTypes: ['User', 'Client'], resourceTypes: ['InventoryUpdate'] },
        },
        // add-inventory-sync (task 8.1; design › §5, TM-SC-5 pattern): the
        // assignment-management action. Admin and order-operations ONLY —
        // system clients are DELIBERATELY EXCLUDED (a machine never repoints
        // a source of truth; design › §5/§11), hence ['User'] only. The
        // resource type matches the delivered service's
        // `resource="InventoryAssignment"`. Reference-only (validation is OFF).
        manageInventoryAssignment: {
          appliesTo: { principalTypes: ['User'], resourceTypes: ['InventoryAssignment'] },
        },
        // add-project-management-core (task 7.1; design › §5): the project-data
        // read action. Users only — PMs via the projectManagementReadCollection
        // / projectManagementReadAssignedRecord permits, admins via the
        // delivered blanket permit. The project-management M2M client is
        // deliberately NOT granted this action (it publishes, it does not
        // read). **add-notification-service (task 8.2):** principalTypes gains
        // 'Client' — the notifications M2M client reads project-task/
        // customerProject data (the deadline sweep + the projectId enrichment),
        // pinned by the Notifications stack's `notificationsProjectRead`
        // named-Client permit (board m-1143: the permit lives there, not here).
        // Reference-only (validation is OFF). Resource types match the
        // delivered service's `resource="ProjectCollection"` /
        // `"ProjectRecord"` decisions (design › §5).
        // add-pm-assignment-and-checklists (task 11.2): readProjectData also
        // applies to the new UnassignedQueue resource type — the queue read
        // (listUnassignedQueue) authorizes readProjectData on UnassignedQueue
        // (the UnassignedQueue permit below), so the reference schema declares
        // the pair. Reference-only (validation is OFF).
        // add-pm-assignment-and-checklists (task 11.8; design › Security and
        // IAM › Cedar — Own follow-ups MyFollowUps resource type; m-3426 (b) /
        // decision m-3527): MyFollowUps joins readProjectData's resourceTypes —
        // the role-free own-follow-ups permit ProjectManagementOwnFollowUpsRead
        // (ProjectManagement stack) authorizes readProjectData on MyFollowUps
        // for every signed-in User. Reference-only (validation is OFF).
        // assign-projects-through-user-groups (task 6.1; design › Security and
        // IAM › Cedar reference schema): GroupQueue joins readProjectData's
        // resourceTypes — the project-management GroupQueue read permits
        // (task 6.2) authorize readProjectData on the owning group's queue.
        // Reference-only (validation is OFF).
        readProjectData: {
          appliesTo: {
            principalTypes: ['User', 'Client'],
            resourceTypes: ['ProjectCollection', 'ProjectRecord', 'UnassignedQueue', 'MyFollowUps', 'GroupQueue'],
          },
        },
        // assign-projects-through-user-groups (task 6.1; design › Security and
        // IAM › Cedar reference schema): the assignment-target read action —
        // gates the eligible-target list (listAssignmentTarget, GET
        // /assignmentTarget). User principals only (an M2M client never lists
        // eligible assignment targets); the only permit is the project-management
        // stack's ProjectManagementReadAssignmentTarget (task 6.2) for a group
        // admin of the owning group, and admins ride the delivered adminFullAccess
        // blanket. Reference-only (validation is OFF); the resource type matches
        // the handler's Cedar `resource="AssignmentTarget"` decision.
        readAssignmentTarget: {
          appliesTo: { principalTypes: ['User'], resourceTypes: ['AssignmentTarget'] },
        },
        // add-pm-assignment-and-checklists (task 11.2; design › Security and
        // IAM › Cedar; ADR-0024 decision 4): the single ownership-sensitive
        // action covering claim/first-assign, assign, transfer, task
        // recall/bypass/transfer, checklist completion and readiness. User
        // principals only — an M2M client never assigns. Resource types match
        // the handler's authorize() calls (services/project-management):
        // - ProjectRecord — owning PM / supervising PGM permits;
        // - ProjectAssignmentRule — TM-3 scoped PGM rule maintenance plus the
        //   unscoped admin/PGM rule read (accepted residual);
        // - ProjectChecklistTemplate — admin + programManager template CRUD;
        // - UnassignedQueue — the handler picks UnassignedQueue for an
        //   unassigned project (claim + first assign authorize here).
        // assign-projects-through-user-groups (task 6.1; design › Security and
        // IAM › Cedar reference schema): GroupQueue joins the resourceTypes —
        // the handler picks GroupQueue for a group-owned row (claim and
        // assign/transfer on the owning group's queue, task 6.2 permits) — and
        // GroupTarget joins it for the any-row group-target decision (targetGroupId
        // on any row) where only the delivered adminFullAccess blanket permits it
        // (no GroupTarget permit exists). Reference-only (validation is OFF).
        manageProjectAssignment: {
          appliesTo: {
            principalTypes: ['User'],
            resourceTypes: [
              'ProjectRecord',
              'ProjectAssignmentRule',
              'ProjectChecklistTemplate',
              'UnassignedQueue',
              'GroupQueue',
              'GroupTarget',
            ],
          },
        },
        // add-project-management-core (task 7.1; design › §5): the project-data
        // write action — PM and order-operations, scoped to assigned customers
        // by the projectManagementManageRecord permit (the M2M client is
        // deliberately NOT granted it; the consumer runs no Cedar step —
        // AR-1). User principals only. Reference-only (validation is OFF).
        manageProjectData: {
          appliesTo: { principalTypes: ['User'], resourceTypes: ['ProjectRecord'] },
        },
        // add-nrm-simulator-and-billing-bridge (task 8.1; design › D10,
        // TM-SC-5 pattern): the billing-instruction lifecycle actions.
        // `submitBillingInstruction` gates instruction creation — granted to
        // the order-operations role AND to system clients (the submitter's
        // machine credential, pinned by client id in the BillingBridge
        // stack's `billingSubmitInstruction` policy); `manageBillingInstruction`
        // gates cancellation — granted to the same set (the order-cancellation
        // flow is a system caller). The RETRY user-only restriction is a
        // handler-side `cognito:groups` check (design › D10), not a schema
        // gate, so both actions apply to ['User', 'Client']. The resource type
        // matches the delivered service's `resource="BillingInstruction"`
        // decisions. Reference-only (validation is OFF).
        submitBillingInstruction: {
          appliesTo: { principalTypes: ['User', 'Client'], resourceTypes: ['BillingInstruction'] },
        },
        manageBillingInstruction: {
          appliesTo: { principalTypes: ['User', 'Client'], resourceTypes: ['BillingInstruction'] },
        },
        // add-model-registry (task 6.1; design › §10): the five model-registry
        // actions. `readModelRegistry` (profile/binding reads + resolution)
        // applies to BOTH principal kinds — the any-authenticated permit
        // `name/modelRegistryRead` (D11/R3: the narrowing option was recorded
        // not taken). The four admin actions are User-only: a Client gets no
        // permit → implicit deny → 403 (the delivered `adminFullAccess`
        // blanket covers admins, which requires `principal is User`).
        // Reference-only (validation is OFF). Resource types match the
        // delivered service's Cedar `resource=` strings (design › §1/§3/§6/§8).
        readModelRegistry: {
          appliesTo: {
            principalTypes: ['User', 'Client'],
            resourceTypes: ['ModelProfile', 'AgentModelBinding'],
          },
        },
        manageModelProfile: {
          appliesTo: { principalTypes: ['User'], resourceTypes: ['ModelProfile'] },
        },
        manageAgentModelBinding: {
          appliesTo: { principalTypes: ['User'], resourceTypes: ['AgentModelBinding'] },
        },
        testModelProfile: {
          appliesTo: { principalTypes: ['User'], resourceTypes: ['ModelProfile'] },
        },
        readModelRegistryAudit: {
          appliesTo: { principalTypes: ['User'], resourceTypes: ['ModelRegistryAudit'] },
        },
        // add-orchestration (task 7.1; design › D14 / Migration Plan 2,
        // m-1129 / TM-ORCH-01): the orchestration command action —
        // order-operations write (admin rides the delivered adminFullAccess
        // blanket). User principals only: the orchestration M2M client
        // publishes events and submits fulfillment reports, it never calls
        // the TMF701 API. Reference-only (validation is OFF); the resource
        // types match the backend's authorize() resource= strings (task
        // 4.1 — the design does not pin them; the policies below use the
        // bare `resource` slot, so they match any of these types).
        orchestrationCommand: {
          appliesTo: {
            principalTypes: ['User'],
            // add-capability-registry (task 1.7; design › §10.3): ManualTask
            // joins orchestrationCommand so manual-task completion is gated by
            // the delivered orchestrationCommand action (orderOperations only).
            resourceTypes: ['ProcessFlow', 'PlanItem', 'FalloutTask', 'ManualTask'],
          },
        },
        // add-orchestration (task 7.1; design › D14, m-1129 / TM-ORCH-01):
        // the NEW orchestration READ action — every read on the TMF701
        // surface and the falloutTask resource requires it. Granted to
        // order-operations + internal (integrationEngineer) and
        // DELIBERATELY NOT to customerProjectManager: orchestration
        // plans/items carry no customer row key, so row-filtering is not
        // implementable at this layer, and token-only reads would expose
        // every customer's plans to any authenticated caller (the Portal's
        // customer-scoped status comes from the project-management
        // projections, row-filtered by assignment — add-vertical-slice-ui).
        // Both actions fail closed (VP outage → 503, never access). User
        // principals only. Reference-only (validation is OFF).
        viewOrchestrationData: {
          appliesTo: {
            principalTypes: ['User'],
            // add-capability-registry (task 1.7; design › §10.3): ManualTask
            // joins viewOrchestrationData so manual-task reads are gated by the
            // delivered orchestration-read action (orderOperations +
            // integrationEngineer; CPM denied).
            resourceTypes: ['ProcessFlow', 'PlanItem', 'FalloutTask', 'OrderStatus', 'ManualTask'],
          },
        },
        // add-notification-service (task 8.2; design › Security and IAM): the
        // notification-rule management action — admin ONLY (rule create/patch/
        // read; admins traverse the delivered adminFullAccess blanket, so no
        // explicit role policy is added — the delivered admin-only precedent,
        // e.g. manageModelProfile). User principals only: the async
        // rule-command path rebuilds the acting context from the envelope's
        // `principal` (the original human caller — a User), so no Client
        // principal ever exercises this action. Reference-only (validation is
        // OFF); the resource types match the delivered service's authorize()
        // resource= strings (NotificationRule).
        manageNotificationRules: {
          appliesTo: { principalTypes: ['User'], resourceTypes: ['NotificationRule'] },
        },
        // add-notification-service (task 8.2; design › Security and IAM): the
        // notification-operations action — delivery list, resend, unresolved
        // list, sweep trigger. Granted to the order-operations role by the
        // `operateNotificationsAccess` permit below (admin traverses the
        // delivered blanket). User principals only (the same envelope-
        // principal reasoning as manageNotificationRules). Reference-only
        // (validation is OFF); the resource types match the delivered
        // service's authorize() resource= strings (NotificationDelivery,
        // NotificationUnresolvedResolution, DeadlineSweep).
        operateNotifications: {
          appliesTo: {
            principalTypes: ['User'],
            resourceTypes: ['NotificationDelivery', 'NotificationUnresolvedResolution', 'DeadlineSweep'],
          },
        },
        // add-entity-audit-trail (task 7.1; design › Security and IAM,
        // m-1555 item 1 / m-1662): the product-order audit-history READ
        // action — gates ONLY the new `GET /auditRecord` history read (order
        // retrieval stays auth-only, the delivered D12 read posture). Granted
        // to order-operations + integrationEngineer users by this stack's
        // `productOrderAuditReadAccess` permit (admin rides the delivered
        // adminFullAccess blanket). The schema registers BOTH principal kinds
        // (the delivered TM-SC-5 pattern), but NO M2M grant exists (no M2M
        // audit-read consumer today): a Client principal gets implicit deny →
        // 403, fail closed. Reference-only (validation is OFF); the resource
        // type matches the delivered service's `resource="ProductOrderAudit"`
        // authorize() call (orders.py `_AUDIT_VIEW_RESOURCE`).
        viewProductOrderData: {
          appliesTo: { principalTypes: ['User', 'Client'], resourceTypes: ['ProductOrderAudit'] },
        },
        // add-four-date-model (task 5.1; ADR-0041, design › Detailed design —
        // Cedar setProductOrderCommitmentDate): the dedicated committed-date
        // action on resource `ProductOrder` (the delivered `resource=
        // "ProductOrder"` authorize() string used by product-ordering). User
        // principals only — the permit below grants it to orderOperations and
        // admins traverse the delivered adminFullAccess blanket; no Client
        // principal (including the CPQ intake client) is granted it. The
        // schema registers it as a reference-only action (validation is OFF),
        // like the other platform actions. Resource type `ProductOrder` is
        // already declared under entityTypes.
        setProductOrderCommitmentDate: {
          appliesTo: { principalTypes: ['User'], resourceTypes: ['ProductOrder'] },
        },
        // add-installed-base-read-and-adopt (task 7.1; design › Security and
        // IAM): the four installed-base / adoption actions. `readInstalledBase`
        // gates the live installed-base reads (both principal kinds — the
        // product-ordering M2M client is pinned by the InventorySync stack's
        // `inventoryReadInstalledBase` named-Client permit, D12; users via the
        // role-keyed permit). `submitAdoptionBatch` gates the sync adoption
        // create (both principal kinds apply, but the seeded policy pins only
        // the order-operations role — the demo submitter is a user role; an
        // unlisted system client is denied, the publish-binding precedent).
        // `manageAdoptionBatch` (cancel/retry) and `viewAdoptionBatch` (the
        // SR-TM-1 read gate) are User-only — system clients are deliberately
        // excluded (a machine never drives fallout recovery or enumerates
        // cross-customer adoption payloads). The resource types match the
        // delivered service's authorize() `resource=` strings (installed_base.py
        // `READ_RESOURCE="InstalledBase"`; adoption.py `BATCH_RESOURCE=
        // "AdoptionBatch"` / `ENTRY_RESOURCE="AdoptionEntry"`). Reference-only
        // (validation is OFF).
        readInstalledBase: {
          appliesTo: { principalTypes: ['User', 'Client'], resourceTypes: ['InstalledBase'] },
        },
        submitAdoptionBatch: {
          appliesTo: { principalTypes: ['User', 'Client'], resourceTypes: ['AdoptionBatch'] },
        },
        manageAdoptionBatch: {
          appliesTo: { principalTypes: ['User'], resourceTypes: ['AdoptionBatch'] },
        },
        viewAdoptionBatch: {
          appliesTo: {
            principalTypes: ['User'],
            resourceTypes: ['AdoptionBatch', 'AdoptionEntry'],
          },
        },
        // add-archetype-registry (task 7.3; design › Security and IAM › Cedar
        // reference schema): the archetype/modifier registry mutation action —
        // gated for User principals only (a Client principal has no `roles`
        // and fails closed). The ONLY permit is
        // `name/serviceCatalogManageArchetypeRegistry` in Galaxy-dev-
        // ServiceCatalog (task 7.1) for `admin` or `serviceDesigner`; NO permit
        // is added here (the delivered adminFullAccess blanket also covers
        // admins). Registry reads and `archetypeResolution` are
        // authentication-only (no Cedar call). Reference-only (validation is
        // OFF); resource type matches the service's `resource=`
        // `ArchetypeRegistryResource`.
        manageArchetypeRegistry: {
          appliesTo: { principalTypes: ['User'], resourceTypes: ['ArchetypeRegistryResource'] },
        },
        // add-capability-registry (task 1.7; design › §10.3, D8 / threat-model
        // V-2): the three additive capability-routing actions.
        // `manageCapabilityRouting` and `viewCapabilityRouting` apply to User
        // principals only (integrationEngineer via the two role policies above;
        // admin via the delivered blanket; no Client permit). `resolveCapability`
        // applies to [User, Client] — users via `capabilityRoutingRead` and the
        // orchestration M2M client via the IntegrationHub stack's named-Client
        // `orchestrationCapabilityResolution` permit. Reference-only (validation
        // is OFF); resource types match the router's Cedar `resource=` strings.
        manageCapabilityRouting: {
          appliesTo: {
            principalTypes: ['User'],
            resourceTypes: ['Capability', 'CapabilityAdapter', 'CapabilityRoute'],
          },
        },
        viewCapabilityRouting: {
          appliesTo: {
            principalTypes: ['User'],
            resourceTypes: ['Capability', 'CapabilityAdapter', 'CapabilityRoute'],
          },
        },
        resolveCapability: {
          appliesTo: { principalTypes: ['User', 'Client'], resourceTypes: ['Capability'] },
        },
        // add-project-hierarchy-model (task 7.1; design › Security and IAM;
        // threat-model S2/I1/I3/E2): the three release-driven-hierarchy
        // actions. `manageRolloutGroup` (group create/rename/assignManager/
        // assignSite/removeSite) and `manageRelease` (release create/addSite/
        // removeSite/release) are customer-scoped command actions — User
        // principals only (an assigned customerProjectManager, granted by the
        // ProjectManagement stack's role-keyed permits; admin rides the
        // delivered adminFullAccess blanket; a Client is denied). Fail closed:
        // an unavailable policy service is 503 PolicyServiceUnavailable, never
        // access. `readProjectReleaseView` is the internal M2M releaseView
        // read — Client principals only, bound to
        // `context.sourceComponent == "product-ordering"` by the additive
        // ProjectManagement-stack permit (never part of the PM user REST
        // surface). The resource types match the hierarchy decision resources
        // (RolloutGroup / Release / ProjectReleaseView). Reference-only
        // (validation is OFF).
        manageRolloutGroup: {
          appliesTo: { principalTypes: ['User'], resourceTypes: ['RolloutGroup'] },
        },
        manageRelease: {
          appliesTo: { principalTypes: ['User'], resourceTypes: ['Release'] },
        },
        readProjectReleaseView: {
          appliesTo: { principalTypes: ['Client'], resourceTypes: ['ProjectReleaseView'] },
        },
        // scope-order-reads-to-assigned-customers (task 5.1; ADR-0050, design ›
        // Security and IAM › Cedar schema): the two dedicated order-read
        // actions — readProductOrderData (collection gate + ProductOrder
        // records) and readServiceOrderData (collection gate + ServiceOrder /
        // ServiceOrderDecomposition records). Both principal kinds apply: users
        // through the five additive permits above, and machine clients through
        // `orderReadClient` (the unchanged GALAXY_AUTH_AUDIENCE lists remain
        // the registered-system boundary). Reference-only (validation is OFF);
        // the resource types match the handlers' Cedar `resource=` strings.
        readProductOrderData: {
          appliesTo: {
            principalTypes: ['User', 'Client'],
            resourceTypes: ['ProductOrderCollection', 'ProductOrder'],
          },
        },
        readServiceOrderData: {
          appliesTo: {
            principalTypes: ['User', 'Client'],
            resourceTypes: ['ServiceOrderCollection', 'ServiceOrder', 'ServiceOrderDecomposition'],
          },
        },
        // add-user-groups (task 5.1; design › Security and IAM › Cedar schema
        // and policies, ADR-0051): the five additive user-group actions. All
        // apply to User principals only (a Client/M2M token holds no permit for
        // any new group action). `manageUserGroup` has no explicit permit (the
        // platform admin rides the delivered adminFullAccess blanket);
        // `manageGroupMembership` is permitted when administeredGroups contains
        // targetGroup; `readUserGroup` covers the collection (administeredGroups
        // non-empty) and the item (contains targetGroup); `searchDirectoryUsers`
        // covers the directory search for a group admin; `readUserGroupAuthority`
        // is the any-authenticated-User booleans-only probe (mirrors
        // modelRegistryRead). Reference-only (validation is OFF); the resource
        // types match the group handlers' Cedar resource= strings.
        manageUserGroup: {
          appliesTo: { principalTypes: ['User'], resourceTypes: ['UserGroup'] },
        },
        manageGroupMembership: {
          appliesTo: { principalTypes: ['User'], resourceTypes: ['UserGroupMember'] },
        },
        readUserGroup: {
          appliesTo: { principalTypes: ['User'], resourceTypes: ['UserGroup', 'UserGroupCollection'] },
        },
        searchDirectoryUsers: {
          appliesTo: { principalTypes: ['User'], resourceTypes: ['UserDirectory'] },
        },
        readUserGroupAuthority: {
          appliesTo: { principalTypes: ['User'], resourceTypes: ['UserGroupAuthority'] },
        },
      },
      entityTypes: {
        // add-pm-assignment-and-checklists (task 11.2): the `User` entity also
        // declares `sub` — the owning-PM leg of the ProjectRecord
        // manageProjectAssignment permit reads `principal.sub` (the caller
        // subject; design › Security and IAM › Cedar / ADR-0024 decision 4).
        User: entityType({
          roles: { type: 'Set', element: { type: 'String' } },
          sub: { type: 'String' },
        }),
        Client: entityType(),
        DemoCollection: entityType(),
        DemoRecord: entityType(),
        IdentityResource: entityType(),
        AuditEntry: entityType(),
        // add-event-hub: the hub's decision resources (the handler passes
        // `resource="Hub"` / `"DeadLetterMessage"` / `"EventEnvelope"`).
        Hub: entityType(),
        DeadLetterMessage: entityType(),
        EventEnvelope: entityType(),
        // add-service-catalog: the service-catalog decision resource.
        ServiceCatalogResource: entityType(),
        // add-product-ordering: the product-order decision resource (the
        // delivered service passes `resource="ProductOrder"` — orders.py
        // `_MANAGE_RESOURCE`; the reference schema matches the code).
        ProductOrder: entityType(),
        // add-intake-routing-and-agreement (task 7.1; design › Security and
        // IAM): the two intake-rule decision resources (the `manageIntakeRules`
        // action's appliesTo). Reference-only (validation is OFF).
        IntakeRoutingRule: entityType(),
        ContractedValueValidationRule: entityType(),
        // add-integration-hub (task 7.1; design › D11 / §8.1): the two
        // integration-hub decision resources. The router passes
        // `resource="IntegrationSystem"` (registry entries, version history,
        // OpenAPI descriptions, test call) and `resource="Mapping"` (mapping
        // CRUD + activation). Reference-only (validation is OFF).
        IntegrationSystem: entityType(),
        Mapping: entityType(),
        // add-service-ordering: the service-order decision resource (the
        // delivered service passes `resource="ServiceOrder"` — design › §5;
        // the reference schema matches the code).
        ServiceOrder: entityType(),
        // add-party-account (task 8.1; design › §6): the party decision
        // resources (the delivered service passes `resource="PartyCollection"`
        // / `"PartyRecord"` / `"PartyInteraction"` / `"PartyReferenceSync"`).
        PartyCollection: entityType(),
        PartyRecord: entityType(),
        PartyInteraction: entityType(),
        PartyReferenceSync: entityType(),
        // add-inventory-sync: the inventory decision resources (the delivered
        // service passes `resource="InventoryUpdate"` /
        // `"InventoryAssignment"` — design › §5 authorize() calls; the
        // reference schema matches the code).
        InventoryUpdate: entityType(),
        InventoryAssignment: entityType(),
        // add-project-management-core (task 7.1; design › §5): the project
        // decision resources (the delivered service passes
        // `resource="ProjectCollection"` / `"ProjectRecord"` — the
        // collection-decision-once + row-filter and per-item patterns).
        ProjectCollection: entityType(),
        ProjectRecord: entityType(),
        // add-pm-assignment-and-checklists (task 11.2; design › Security and
        // IAM › Cedar; ADR-0024 decisions 5/6): the new project-management
        // decision resources — UnassignedQueue (the shared claim pool; queue
        // read + claim/first-assign), ProjectAssignmentRule (TM-3 rule
        // maintenance + the unscoped rule read) and ProjectChecklistTemplate
        // (checklist template CRUD). The service passes exactly these bare
        // entityType strings. Reference-only (validation is OFF).
        UnassignedQueue: entityType(),
        ProjectAssignmentRule: entityType(),
        ProjectChecklistTemplate: entityType(),
        // add-pm-assignment-and-checklists (task 11.8; design › Security and
        // IAM › Cedar — Own follow-ups MyFollowUps resource type; m-3426 (b) /
        // decision m-3527): the MyFollowUps decision resource — the role-free
        // readProjectData permit (ProjectManagementOwnFollowUpsRead in the
        // ProjectManagement stack) authorizes every signed-in User's own
        // follow-ups read against it; M2M Client principals are excluded by
        // `principal is User`. Reference-only (validation is OFF).
        MyFollowUps: entityType(),
        // assign-projects-through-user-groups (task 6.1; design › Security and
        // IAM › Cedar reference schema): the three new group-assignment decision
        // resources — GroupQueue (the group-owned queue: readProjectData and the
        // group-owned claim/assign manageProjectAssignment decisions),
        // GroupTarget (the any-row targetGroupId decision, no permit beyond
        // adminFullAccess) and AssignmentTarget (the readAssignmentTarget
        // eligible-target list). Empty attribute records, reference-only
        // (validation is OFF).
        GroupQueue: entityType(),
        GroupTarget: entityType(),
        AssignmentTarget: entityType(),
        // add-nrm-simulator-and-billing-bridge (task 8.1; design › D10): the
        // billing-instruction decision resource (the delivered service passes
        // `resource="BillingInstruction"` for the submit/manage decisions).
        BillingInstruction: entityType(),
        // add-model-registry (task 6.1; design › §10): the model-registry
        // decision resources (the delivered service passes `resource=
        // "ModelProfile"` / `"AgentModelBinding"` / `"ModelRegistryAudit"` —
        // design › §1/§3/§6/§8; the reference schema matches the code).
        ModelProfile: entityType(),
        AgentModelBinding: entityType(),
        ModelRegistryAudit: entityType(),
        // add-orchestration (task 7.1; design › D14): the orchestration
        // decision resources (the delivered service passes
        // `resource="ProcessFlow"` / `"PlanItem"` / `"FalloutTask"` /
        // `"OrderStatus"` — task 4.1 authorize() calls; the reference schema
        // matches the code).
        ProcessFlow: entityType(),
        PlanItem: entityType(),
        FalloutTask: entityType(),
        OrderStatus: entityType(),
        // add-entity-audit-trail (task 7.1; design › Security and IAM): the
        // product-order audit-history decision resource (the delivered
        // service passes `resource="ProductOrderAudit"` — orders.py
        // `_AUDIT_VIEW_RESOURCE`; the reference schema matches the code).
        ProductOrderAudit: entityType(),
        // add-installed-base-read-and-adopt (task 7.1; design › Security and
        // IAM): the installed-base / adoption decision resources (the delivered
        // service passes `resource="InstalledBase"` / `"AdoptionBatch"` /
        // `"AdoptionEntry"` — installed_base.py / adoption.py authorize()
        // calls; the reference schema matches the code).
        InstalledBase: entityType(),
        AdoptionBatch: entityType(),
        AdoptionEntry: entityType(),
        // add-notification-service (task 8.2): the notification decision
        // resources referenced by the `manageNotificationRules` /
        // `operateNotifications` actions' appliesTo. These were added to the
        // actions but the entityTypes were never declared, so PutSchema (and
        // therefore the CFN PolicyStore update) failed type resolution
        // ("failed to resolve types: NotificationUnresolvedResolution,
        // NotificationDelivery, DeadlineSweep, NotificationRule") — latent
        // while validation is OFF and the stack was not redeployed. Declared
        // here so the reference schema resolves (validation stays OFF).
        NotificationRule: entityType(),
        NotificationDelivery: entityType(),
        NotificationUnresolvedResolution: entityType(),
        DeadlineSweep: entityType(),
        // add-archetype-registry (task 7.3): the archetype/modifier registry
        // decision resource referenced by the `manageArchetypeRegistry`
        // action's appliesTo.
        ArchetypeRegistryResource: entityType(),
        // add-capability-registry (task 1.7; design › §10.3): the capability
        // routing decisions resources and the manual-task decision resource.
        // Empty attribute records like the delivered decision resources;
        // reference-only (validation is OFF).
        Capability: entityType(),
        CapabilityAdapter: entityType(),
        CapabilityRoute: entityType(),
        ManualTask: entityType(),
        // add-project-hierarchy-model (task 7.1; design › Security and IAM):
        // the release-driven-hierarchy decision resources referenced by the
        // three new actions' appliesTo above (the delivered project-management
        // service passes resource="RolloutGroup" / "Release" for the new
        // commands and "ProjectReleaseView" for the internal M2M releaseView
        // read; the reference schema matches the code). Reference-only
        // (validation is OFF).
        RolloutGroup: entityType(),
        Release: entityType(),
        ProjectReleaseView: entityType(),
        // scope-order-reads-to-assigned-customers (task 5.1; ADR-0050, design ›
        // Security and IAM › Cedar schema): the three new order-read decision
        // resources — the collection gate types (ProductOrderCollection,
        // ServiceOrderCollection) and the decomposition-status record type
        // (ServiceOrderDecomposition). ProductOrder and ServiceOrder already
        // exist above. Reference-only (validation is OFF).
        ProductOrderCollection: entityType(),
        ServiceOrderCollection: entityType(),
        ServiceOrderDecomposition: entityType(),
        // add-user-groups (task 5.1; design › Security and IAM › Cedar schema
        // and policies): the five additive user-group decision resources —
        // UserGroup (item), UserGroupCollection (list gate), UserGroupMember
        // (membership add/remove), UserDirectory (user search) and
        // UserGroupAuthority (authority probe). Empty attribute records,
        // reference-only (validation is OFF).
        UserGroup: entityType(),
        UserGroupCollection: entityType(),
        UserGroupMember: entityType(),
        UserDirectory: entityType(),
        UserGroupAuthority: entityType(),
      },
    },
  };
}