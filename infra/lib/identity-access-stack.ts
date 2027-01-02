import * as path from 'node:path';
import * as cdk from 'aws-cdk-lib';
import * as iam from 'aws-cdk-lib/aws-iam';
import { HttpMethod } from 'aws-cdk-lib/aws-apigatewayv2';
import { HttpLambdaIntegration } from 'aws-cdk-lib/aws-apigatewayv2-integrations';
import { CfnOutput, Duration, Tags, Validations } from 'aws-cdk-lib';
import { GalaxyHttpApi } from './constructs/galaxy-http-api';
import { GalaxyPythonFunction } from './constructs/galaxy-python-function';
import type { Construct } from 'constructs';

/**
 * The identity-access stack (add-notification-service task 8.4; design ›
 * Stack layout › Audience wiring — board m-2029): the identity-access HTTP
 * API, split OUT of `Galaxy-dev-Identity` into its own stack
 * `Galaxy-dev-IdentityAccess` that deploys AFTER `Galaxy-dev-ComponentIdentities`.
 *
 * **Why the split (the m-2029 cycle):** the identity-access API used to live
 * in `Galaxy-dev-Identity`, which deploys BEFORE `Galaxy-dev-ComponentIdentities`
 * (ComponentIdentities consumes Identity's user pool). The notifications M2M
 * client id (ComponentIdentities `PUBLISHER_REGISTRY`, ADR-0004) therefore
 * could NOT join the identity-access API's `GALAXY_AUTH_AUDIENCE` from
 * Identity — a client-id token reference there would close a CFN stack cycle
 * (the m-1143 lesson: client-id-pinned references live in the consuming
 * component's stack, never in Identity). Until the split, the notifications
 * M2M client's identity-access reads (`user`/`userRole`/`role`/
 * `customerAssignment` — the `role:`/`user:`/`projectPm` resolution legs)
 * 401'd InvalidAudience. This stack deploys after ComponentIdentities, so
 * the audience entry is cycle-free.
 *
 * **What stays in Identity:** the user pool, the Cedar policy store, the
 * M2M-provisioning CR, the DSQL-migrations CR and the seed CRs. Only the
 * handler Lambda + HTTP API + routes + grants move here. The ADR-0003/0004
 * registry convention is preserved (the notifications client stays a
 * ComponentIdentities `PUBLISHER_REGISTRY` entry — never moved into Identity).
 *
 * **Endpoint change:** the identity-access API URL changes (new stack → new
 * API). The only programmatic consumer is `Galaxy-dev-Notifications` (not
 * yet deployed — nothing live breaks); the runbook/demo/e2e references
 * update with it (tech-writer/test-engineer carry — board m-2042).
 *
 * Deploy order: Foundation → Identity → ComponentIdentities →
 * **IdentityAccess** → EventHub → … → Notifications.
 */
export interface IdentityAccessStackProps extends cdk.StackProps {
  /** DSQL cluster endpoint (Foundation) — `GALAXY_DSQL_HOST`. */
  readonly dsqlClusterEndpoint: string;
  /** DSQL cluster ARN (Foundation) — for the `dsql:DbConnect`/`DbConnectAdmin` IAM grants. */
  readonly dsqlClusterArn: string;
  /** Shared idempotency table name (Foundation) — `IDEMPOTENCY_TABLE_NAME`. */
  readonly idempotencyTableName: string;
  /** The EXISTING Verified Permissions policy store id (Identity) — `GALAXY_VP_POLICY_STORE_ID`. */
  readonly policyStoreId: string;
  /** The policy store's ARN (Identity) — the `verifiedpermissions:IsAuthorized` grant targets THIS ARN (never a hand-built ARN string). */
  readonly policyStoreArn: string;
  /** The Cognito user pool id (Identity) — `GALAXY_AUTH_ISSUER` + `GALAXY_AUTH_JWKS_URL`. */
  readonly userPoolId: string;
  /** The Cognito user pool ARN (Identity) — IAM scope for the group/admin grants. */
  readonly userPoolArn: string;
  /** The PKCE client id (Identity) — part of `GALAXY_AUTH_AUDIENCE`. */
  readonly webClientClientId: string;
  /** The confidential M2M client id (Identity — the M2M-provisioning CR's returned ClientId token). */
  readonly m2mClientId: string;
  /**
   * The notifications M2M client id (ComponentIdentities `PUBLISHER_REGISTRY`,
   * ADR-0004) — joins `GALAXY_AUTH_AUDIENCE` so the notifications consumer's
   * identity-access READ tokens (user/userRole/role/customerAssignment) pass
   * audience validation. **This is the entry that was cycle-unwireable from
   * `Galaxy-dev-Identity` (board m-2029)** — this stack deploys AFTER
   * ComponentIdentities, so the reference is cycle-free.
   */
  readonly notificationsM2mClientId: string;
}

export class IdentityAccessStack extends cdk.Stack {
  /**
   * The identity-access HTTP API endpoint (add-notification-service task 8.4:
   * the Notifications stack's `GALAXY_IDENTITY_ACCESS_API_URL` base — the
   * recipient resolution reads role holders / user emails / customerAssignment
   * here; fixed — no SSRF surface).
   */
  public readonly apiEndpoint: string;

  constructor(scope: Construct, id: string, props: IdentityAccessStackProps) {
    super(scope, id, props);

    // One stack = one component group; the aspect checks this stack-level tag.
    Tags.of(this).add('component', 'identity-access');

    const region = this.region;
    const account = this.account;

    // Group-deletion guard (task 6.3; design › Security and IAM ›
    // Least-privilege permissions per function and Configuration): the SSM
    // parameter NAME (`/galaxy/<env>/project-management/api-endpoint`) and its
    // EXACT ARN, composed from this stack's own account and region context —
    // never a reference to the project-management stack (no dependency cycle,
    // deploy order unchanged) and never a wildcard. No aws-ssm construct import:
    // the grant is a plain IAM statement on the exact ARN string.
    const ssmEnv = this.node.tryGetContext('env') ?? 'dev';
    const pmApiEndpointParameterName = `/galaxy/${ssmEnv}/project-management/api-endpoint`;
    const pmApiEndpointParameterArn = `arn:aws:ssm:${region}:${account}:parameter/galaxy/${ssmEnv}/project-management/api-endpoint`;

    // ------------------------------------------------ identity-access HTTP API
    // The authorizer seam is deliberately UNSET (design › Authentication:
    // handler-side JWT auth via `tmf_handler(auth=AuthConfig(...))`, not a
    // gateway authorizer). The stage throttle (100 rps / 50 burst, the
    // GalaxyHttpApi default) bounds unauthenticated traffic reaching the
    // Lambda. The API name changes with the stack move (`galaxy-dev-identity`
    // → `galaxy-dev-identity-access`) — a new API, hence the new endpoint
    // (board m-2042's endpoint-change note).
    const identityAccessApi = new GalaxyHttpApi(this, 'IdentityAccessApi', {
      component: 'identity-access',
      apiName: 'galaxy-dev-identity-access',
      description: 'Galaxy identity-access API (TMF672-shaped admin + demo collection)',
    });

    // The identity-access handler Lambda. HANDLER CONVENTION (unchanged from
    // the Identity hosting): a single router module
    // `identity_access.router.handler` dispatches by path+method to the
    // per-resource `tmf_handler(..., auth=AuthConfig(...))` handlers. Every
    // contract route below is wired to this one Lambda.
    const identityAccessFunction = new GalaxyPythonFunction(this, 'IdentityAccessFunction', {
      component: 'identity-access',
      entry: path.join(__dirname, '..', '..', 'services', 'identity-access'),
      handler: 'identity_access.router.handler',
      description: 'Galaxy identity-access handlers (add-identity-access)',
      timeout: Duration.seconds(30),
      environment: {
        GALAXY_DSQL_HOST: props.dsqlClusterEndpoint,
        GALAXY_DSQL_REGION: region,
        // ICA-12: connects as the `admin` DSQL role (the delivered pattern;
        // a custom role would need a CREATE ROLE bootstrap no stack performs).
        GALAXY_DSQL_USER: 'admin',
        GALAXY_VP_POLICY_STORE_ID: props.policyStoreId,
        GALAXY_AUTH_ISSUER: `https://cognito-idp.${region}.amazonaws.com/${props.userPoolId}`,
        GALAXY_AUTH_JWKS_URL: `https://cognito-idp.${region}.amazonaws.com/${props.userPoolId}/.well-known/jwks.json`,
        // Allowed aud/client_id: the PKCE client id + the M2M client id (the
        // Identity M2M-provisioning CR's returned ClientId, resolved at
        // deploy) + the notifications M2M client id (ComponentIdentities —
        // THE entry the m-2029 cycle blocked from Identity; cycle-free here
        // because this stack deploys after ComponentIdentities).
        GALAXY_AUTH_AUDIENCE: `${props.webClientClientId},${props.m2mClientId},${props.notificationsM2mClientId}`,
        IDEMPOTENCY_TABLE_NAME: props.idempotencyTableName,
        // Group-deletion guard (task 6.3; design › Configuration): the SSM
        // parameter NAME the guard reads at invocation. The project-management
        // stack is the parameter's sole writer; the guard shape-validates the
        // resolved value before sending any token (ADV-3).
        GALAXY_PM_API_ENDPOINT_PARAMETER: pmApiEndpointParameterName,
        // GALAXY_POLICY_FORCE_FAIL is NEVER set here (test-only toggle, TM-20).
      },
      policyStatements: [
        new iam.PolicyStatement({
          actions: ['verifiedpermissions:IsAuthorized'],
          resources: [props.policyStoreArn],
        }),
        new iam.PolicyStatement({
          actions: ['dsql:DbConnect', 'dsql:DbConnectAdmin'],
          resources: [props.dsqlClusterArn],
        }),
        new iam.PolicyStatement({
          // Powertools idempotency uses GetItem (read), PutItem (save in-progress),
          // UpdateItem (save success/failure), ConditionCheckItem (conditional
          // writes) and DeleteItem (cleanup); the DELETE/POST commands 500'd with
          // AccessDenied on UpdateItem until all five were granted (found at
          // deploy smoke, add-identity-access).
          actions: [
            'dynamodb:GetItem',
            'dynamodb:PutItem',
            'dynamodb:UpdateItem',
            'dynamodb:ConditionCheckItem',
            'dynamodb:DeleteItem',
          ],
          resources: [`arn:aws:dynamodb:${region}:${account}:table/${props.idempotencyTableName}`],
        }),
        new iam.PolicyStatement({
          actions: [
            'cognito-idp:AdminDisableUser',
            'cognito-idp:ListGroups',
            'cognito-idp:CreateGroup',
            'cognito-idp:AdminAddUserToGroup',
            'cognito-idp:AdminRemoveUserFromGroup',
            // ICA-11 (least privilege, AGENTS.md §8.6): AdminCreateUser and
            // AdminGetUser stay dropped — no handler uses them (user creation
            // is the seed custom resource's job). ListUsers was dropped there
            // too, but backend fix 7564cb4 added CognitoClient.username_for_sub
            // (sub → username via a server-side sub filter), used by
            // admin_disable_user and add/remove_user_to_group — without it those
            // routes 500 with AccessDeniedException (defect test-cld-3).
            'cognito-idp:ListUsers',
            // patch_role's rename sequence deletes the old Cognito group after
            // migrating members (roles.py). Without this grant the rename fails
            // with AccessDenied AFTER the DSQL rename + new-group creation,
            // leaving the old group alive with all its members (stale privilege
            // grant) — security review SR-04 / ICA-06.
            'cognito-idp:DeleteGroup',
          ],
          resources: [props.userPoolArn],
        }),
        new iam.PolicyStatement({
          // Group-deletion guard (task 6.3; design › Security and IAM ›
          // Least-privilege permissions per function; threat-model RR-3, E-10,
          // ADV-3): read-only on the EXACT parameter ARN — no wildcard, no
          // ssm:GetParameters, no ssm:DescribeParameters, no write verb and no
          // new egress grant. Composed from this stack's own region/account;
          // the project-management stack remains the parameter's sole writer.
          actions: ['ssm:GetParameter'],
          resources: [pmApiEndpointParameterArn],
        }),
      ],
    });

    // Wire every contract route (contracts/openapi/identity-access.yaml, basePath
    // /tmf-api/identityAccessManagement/v1) to the identity Lambda.
    const integration = new HttpLambdaIntegration('IdentityAccessIntegration', identityAccessFunction);
    const base = '/tmf-api/identityAccessManagement/v1';
    const routes: Array<{ path: string; methods: HttpMethod[] }> = [
      { path: `${base}/role`, methods: [HttpMethod.GET, HttpMethod.POST] },
      { path: `${base}/role/{id}`, methods: [HttpMethod.GET, HttpMethod.PATCH] },
      { path: `${base}/userRole`, methods: [HttpMethod.GET, HttpMethod.POST] },
      { path: `${base}/userRole/{id}`, methods: [HttpMethod.GET, HttpMethod.DELETE] },
      { path: `${base}/user`, methods: [HttpMethod.GET] },
      { path: `${base}/user/{id}`, methods: [HttpMethod.GET] },
      { path: `${base}/user/{id}/deactivate`, methods: [HttpMethod.POST] },
      // add-user-groups (task 5.2): user group resources (contract 1.3.0).
      // Routes only — the router's existing VP/DSQL/idempotency/Cognito grants
      // and environment variables already cover the four new DSQL tables.
      { path: `${base}/userGroup`, methods: [HttpMethod.GET, HttpMethod.POST] },
      {
        path: `${base}/userGroup/{id}`,
        methods: [HttpMethod.GET, HttpMethod.PATCH, HttpMethod.DELETE],
      },
      { path: `${base}/userGroupMember`, methods: [HttpMethod.POST] },
      { path: `${base}/userGroupMember/{id}`, methods: [HttpMethod.DELETE] },
      { path: `${base}/userGroupAuthority`, methods: [HttpMethod.GET] },
      { path: `${base}/customerAssignment`, methods: [HttpMethod.GET, HttpMethod.POST] },
      { path: `${base}/customerAssignment/{id}`, methods: [HttpMethod.GET, HttpMethod.DELETE] },
      { path: `${base}/programAssignment`, methods: [HttpMethod.GET, HttpMethod.POST] },
      { path: `${base}/programAssignment/{id}`, methods: [HttpMethod.GET, HttpMethod.DELETE] },
      { path: `${base}/auditEntry`, methods: [HttpMethod.GET] },
      { path: `${base}/auditEntry/{id}`, methods: [HttpMethod.GET] },
      { path: `${base}/demoCustomer`, methods: [HttpMethod.GET] },
      { path: `${base}/demoCustomer/{id}`, methods: [HttpMethod.GET] },
      { path: `${base}/demoCustomerRecord`, methods: [HttpMethod.GET] },
      { path: `${base}/demoCustomerRecord/{id}`, methods: [HttpMethod.GET] },
    ];
    for (const route of routes) {
      identityAccessApi.api.addRoutes({
        path: route.path,
        methods: route.methods,
        integration,
      });
    }

    // ---------------------------------------------------------------- outputs
    this.apiEndpoint = identityAccessApi.api.apiEndpoint;
    new CfnOutput(this, 'IdentityAccessApiUrl', {
      value: identityAccessApi.api.apiEndpoint,
      description: 'Identity-access HTTP API endpoint (task 8.4 split — the old Galaxy-dev-Identity IdentityApiUrl)',
    });

    // ---------------------------------------------------------- acknowledgments
    // Documented cdk-nag suppressions (written reasons), moved with the API
    // from the Identity stack (add-notification-service task 8.4).

    // APIG4 — the identity-access API authenticates in the handler
    // (tmf_handler with auth=AuthConfig(...)), not at the gateway (design ›
    // Authentication). The authorizer seam is deliberately unset;
    // unauthenticated requests reach the Lambda (stage-throttled 100 rps /
    // 50 burst) and are rejected with a TMF 401.
    Validations.of(identityAccessApi).acknowledge({
      id: 'AwsSolutions-APIG4',
      reason:
        'Handler-side JWT auth (tmf_handler auth=AuthConfig) is the decided mechanism ' +
        '(design › Authentication); the gateway authorizer seam is deliberately unset. ' +
        'Unauthenticated requests are throttled at the stage and rejected with a TMF 401 ' +
        'in application code.',
    });

    // L1 — Galaxy standardizes on Python 3.13 (AGENTS.md §5); AwsSolutions-L1
    // compares against the latest runtime known to aws-cdk-lib 2.278
    // (python3.15), which Galaxy does not target.
    Validations.of(identityAccessFunction).acknowledge({
      id: 'AwsSolutions-L1',
      reason:
        'Galaxy standardizes on Python 3.13 (AGENTS.md section 5); AwsSolutions-L1 compares ' +
        'against the latest runtime known to aws-cdk-lib 2.278 (python3.15), which Galaxy ' +
        'does not target.',
    });
    // IAM4 — the execution role carries the standard AWS-managed CloudWatch
    // Logs policy (AWSLambdaBasicExecutionRole) plus scoped least-privilege
    // inline statements (design › Security and IAM).
    if (identityAccessFunction.role) {
      Validations.of(identityAccessFunction.role).acknowledge({
        id: 'AwsSolutions-IAM4',
        reason:
          'The Lambda execution role uses the AWS-managed AWSLambdaBasicExecutionRole policy ' +
          '(CloudWatch Logs write only), the standard minimal Lambda role, plus scoped ' +
          'least-privilege inline statements (design › Security and IAM).',
      });
    }
  }
}