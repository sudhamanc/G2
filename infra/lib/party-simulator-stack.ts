import * as path from 'node:path';
import * as cdk from 'aws-cdk-lib';
import * as dynamodb from 'aws-cdk-lib/aws-dynamodb';
import * as iam from 'aws-cdk-lib/aws-iam';
import * as cr from 'aws-cdk-lib/custom-resources';
import { HttpMethod } from 'aws-cdk-lib/aws-apigatewayv2';
import { HttpLambdaIntegration } from 'aws-cdk-lib/aws-apigatewayv2-integrations';
import { CfnOutput, Duration, RemovalPolicy, Tags, Validations } from 'aws-cdk-lib';
import { GalaxyHttpApi } from './constructs/galaxy-http-api';
import { GalaxyPythonFunction } from './constructs/galaxy-python-function';
import { bundledContentHash } from './cr-trigger';
import type { Construct } from 'constructs';

/**
 * The party simulator stack (add-party-account task 8.2; design › §8, D8,
 * ADR-0008 shape): the customer source-of-truth stand-in deployed as a
 * standalone external-system unit with its own HTTP API and router Lambda.
 * The **data endpoints** (`/customers`, `/partyRoles`, `/billingAccounts`)
 * are vendor-style and UNAUTHENTICATED (they stand in for a real
 * source-of-truth API reachable over the public internet; the spec scopes
 * admin protection to the control endpoints only — D8, flagged for the
 * security reviewer). The **control API** (`/_sim/party/*`: scenario
 * selection, configuration, seeding, reset) is handler-side Cognito JWT +
 * the delivered `admin` role (the CPQ-simulator D7 pattern — no new role, no
 * new Cedar policy).
 *
 * **No M2M client** (D8): the simulator makes no outbound calls (party-
 * account pulls from it), so it has no ComponentIdentities entry and its
 * client id is NOT in the hub audience. No DSQL, no Verified Permissions, no
 * VPC anywhere.
 *
 * Deploy order: Foundation → Identity → ComponentIdentities → EventHub →
 * **PartySimulator** → PartyAccount. The stack depends on Identity only
 * (the control-API JWT issuer/audience); it is otherwise independent.
 *
 * The authorizer seam is deliberately UNSET (handler-side auth, D8); the
 * stage throttle is explicit (rate 100 / burst 50 — the delivered values).
 * One root proxy route covers the data paths AND the `/_sim/party/*`
 * control paths (the router dispatches; contract › servers url `/`).
 *
 * **Seed custom resource:** `SeedFunction` + `Custom::GalaxyPartySimulatorSeed`
 * get-or-creates the `CONFIG#current` run config and the three `SEED#*`
 * snapshots idempotently at deploy time (design › §8, the m-0120
 * CFN-Provider-onEvent precedent). The seeded customers' external ids are
 * aligned with the identity-access demo customer keys (`customer-a`,
 * `customer-b` — D7/ADR-0011). The handler
 * `party_simulator.seed.lambda_handler` is a thin CFN wrapper around the
 * seed (owned by backend-developer; task 7.1 — flagged on the board).
 */
export interface PartySimulatorStackProps extends cdk.StackProps {
  /** The Cognito user pool id (Identity) — the control-API JWT issuer. */
  readonly userPoolId: string;
  /**
   * The PKCE web client id (Identity) — the control-API audience. The
   * simulator's control API authenticates human admins (the `admin` role), so
   * the audience is the web client, NOT an M2M client (design › D8).
   */
  readonly webClientClientId: string;
}

/** The simulator's run-state table (design › §8). */
const STATE_TABLE = 'party-simulator-state';

export class PartySimulatorStack extends cdk.Stack {
  /** The simulator API endpoint (party-account's `PARTY_SYSTEM_BASE_URL`, D10). */
  public readonly apiEndpoint: string;

  constructor(scope: Construct, id: string, props: PartySimulatorStackProps) {
    super(scope, id, props);

    // One stack = one component group; the aspect checks this stack-level tag.
    Tags.of(this).add('component', 'party-simulator');

    const region = this.region;
    const account = this.account;

    // ------------------------------------------------------- state table (CR)
    // Ephemeral single-reader run state (design › §8, the CPQ-simulator store
    // pattern): on-demand, PK `pk` / SK `sk`, GSI `gsi1` (`entity` +
    // `created_at` epoch millis — the time-ordered listing index). No TTL:
    // the design's state table carries no TTL column (reset =
    // delete-and-reseed). On-demand + PITR off in dev (galaxy-aws-deploy
    // skill); idle cost ≈ $0.
    const stateTable = new dynamodb.Table(this, 'PartySimulatorStateTable', {
      tableName: STATE_TABLE,
      billingMode: dynamodb.BillingMode.PAY_PER_REQUEST,
      partitionKey: { name: 'pk', type: dynamodb.AttributeType.STRING },
      sortKey: { name: 'sk', type: dynamodb.AttributeType.STRING },
      removalPolicy: RemovalPolicy.DESTROY,
    });
    stateTable.addGlobalSecondaryIndex({
      indexName: 'gsi1',
      partitionKey: { name: 'entity', type: dynamodb.AttributeType.STRING },
      sortKey: { name: 'created_at', type: dynamodb.AttributeType.NUMBER },
      projectionType: dynamodb.ProjectionType.ALL,
    });

    const stateTableArn = `arn:aws:dynamodb:${region}:${account}:table/${STATE_TABLE}`;

    // ---------------------------------------------------------------- API (CR)
    // The authorizer seam is deliberately UNSET (handler-side auth, D8: the
    // data endpoints are vendor-style and unauthenticated; the control API
    // authenticates in the handler — Cognito JWT + the delivered `admin`
    // role). The stage throttle is explicit (rate 100 / burst 50 — the
    // delivered values). One root proxy route covers the data paths AND the
    // `/_sim/party/*` control paths (the router dispatches).
    const simulatorApi = new GalaxyHttpApi(this, 'PartySimulatorApi', {
      component: 'party-simulator',
      apiName: 'galaxy-dev-party-simulator',
      description: 'Galaxy party simulator (vendor data API + /_sim/party control API)',
      throttle: { rateLimit: 100, burstLimit: 50 },
    });

    // The router Lambda. 512 MB / 60 s: the configurable `latencyMs` can
    // stall a data call (demo-scale); the API Gateway 29 s ceiling bounds
    // the synchronous path regardless.
    const apiFunction = new GalaxyPythonFunction(this, 'PartySimulatorApiFunction', {
      component: 'party-simulator',
      entry: path.join(__dirname, '..', '..', 'simulators', 'party'),
      handler: 'party_simulator.router.handler',
      description: 'Galaxy party simulator handlers (add-party-account)',
      memorySize: 512,
      timeout: Duration.seconds(60),
      environment: {
        // Handler-side JWT auth (design › D8): the control API authenticates
        // human admins; the audience is the PKCE web client. The data
        // endpoints are unauthenticated (vendor-style stand-in).
        GALAXY_AUTH_ISSUER: `https://cognito-idp.${region}.amazonaws.com/${props.userPoolId}`,
        GALAXY_AUTH_JWKS_URL: `https://cognito-idp.${region}.amazonaws.com/${props.userPoolId}/.well-known/jwks.json`,
        GALAXY_AUTH_AUDIENCE: props.webClientClientId,
        // The run-state table (design › §8). No M2M client (D8 — the
        // simulator makes no outbound calls), no DSQL, no VP.
        PARTY_STATE_TABLE_NAME: STATE_TABLE,
      },
      policyStatements: [
        // DynamoDB on the run-state table ONLY (design › §8 — no DSQL, no VP,
        // no M2M, no VPC). DeleteItem is included: `/_sim/party/reset` is
        // delete-and-reseed (design › §8).
        new iam.PolicyStatement({
          actions: [
            'dynamodb:GetItem',
            'dynamodb:PutItem',
            'dynamodb:UpdateItem',
            'dynamodb:Query',
            'dynamodb:DeleteItem',
          ],
          resources: [stateTableArn, `${stateTableArn}/index/*`],
        }),
      ],
    });

    const integration = new HttpLambdaIntegration('PartySimulatorIntegration', apiFunction);
    simulatorApi.api.addRoutes({
      path: '/{proxy+}',
      methods: [HttpMethod.ANY],
      integration,
    });

    this.apiEndpoint = simulatorApi.api.apiEndpoint;

    // ------------------------------------------------- seed custom resource (CR)
    // Get-or-create the seeded state at deploy time (design › §8, the m-0120
    // CFN-Provider-onEvent precedent — NOT lazy seed-on-first-use): the
    // `CONFIG#current` run config and the three `SEED#*` snapshots
    // (customers/partyRoles/billingAccounts), idempotently (get-or-create by
    // `pk`; an existing item is never overwritten, so a redeploy cannot wipe
    // an operator's configuration or clear live records — reset is the
    // explicit clear). The seeded customers' external ids are aligned with
    // the identity-access demo customer keys (`customer-a`, `customer-b` —
    // D7/ADR-0011). The handler `party_simulator.seed.lambda_handler` is a
    // thin CFN wrapper around the seed (owned by backend-developer; task
    // 7.1). IAM: DynamoDB get-or-create verbs on the state table only (no
    // DeleteItem — the seed never deletes).
    const seedFunction = new GalaxyPythonFunction(this, 'SeedFunction', {
      component: 'party-simulator',
      entry: path.join(__dirname, '..', '..', 'simulators', 'party'),
      handler: 'party_simulator.seed.lambda_handler',
      description: 'Galaxy party simulator seed custom resource (add-party-account)',
      timeout: Duration.minutes(2),
      environment: {
        PARTY_STATE_TABLE_NAME: STATE_TABLE,
      },
      policyStatements: [
        // Get-or-create verbs on the state table only (design › §8). The seed
        // path is get_item + put_item (conditional) by `pk` — nothing else —
        // so the grant is exactly GetItem + PutItem (least privilege §8.6):
        // no UpdateItem, no Query, no DeleteItem, and no `index/*` wildcard
        // (the seed role stays wildcard-free — no IAM5).
        new iam.PolicyStatement({
          actions: ['dynamodb:GetItem', 'dynamodb:PutItem'],
          resources: [stateTableArn],
        }),
      ],
    });
    const seedProvider = new cr.Provider(this, 'SeedProvider', {
      onEventHandler: seedFunction,
    });
    new cdk.CustomResource(this, 'PartySimulatorSeed', {
      serviceToken: seedProvider.serviceToken,
      resourceType: 'Custom::GalaxyPartySimulatorSeed',
      // Content trigger (board m-2078): the hash of the bundled seed set (the
      // Lambda's shipped `src/`). CFN re-invokes a custom resource only on a
      // PROPERTY change, never on a Lambda-code-only update, so without this the
      // CR would not re-run when a change adds seed data. The handler is
      // idempotent (get-or-create; an existing item is never overwritten).
      properties: { contentHash: bundledContentHash(seedFunction.entry) },
    });

    // ---------------------------------------------------------------- outputs
    new CfnOutput(this, 'ApiEndpoint', {
      value: simulatorApi.api.apiEndpoint,
      description: 'Party simulator API endpoint (party-account PARTY_SYSTEM_BASE_URL, D10)',
    });
    new CfnOutput(this, 'StateTableName', {
      value: STATE_TABLE,
      description: 'Party simulator run-state table',
    });

    // ---------------------------------------------------------- acknowledgments
    // Documented cdk-nag suppressions (written reasons), matching the
    // cpq-simulator / service-catalog stacks.

    // APIG4 — the control API authenticates in the handler (handler-side
    // Cognito JWT + the delivered `admin` role, design › D8), not at the
    // gateway. The authorizer seam is deliberately unset; unauthenticated
    // requests are throttled at the stage (rate 100 / burst 50) and the
    // control endpoints are rejected with a TMF 401. The DATA endpoints are
    // vendor-style and unauthenticated BY DESIGN (D8 — they stand in for a
    // real source-of-truth API reachable over the public internet; the spec
    // scopes admin protection to the control endpoints only; flagged for the
    // security reviewer).
    Validations.of(simulatorApi).acknowledge({
      id: 'AwsSolutions-APIG4',
      reason:
        'Handler-side JWT auth on the control API (handler-side Cognito JWT + the delivered ' +
        'admin role, design › D8) is the decided mechanism; the gateway authorizer seam is ' +
        'deliberately unset. Unauthenticated control requests are throttled at the stage ' +
        '(rateLimit 100 / burstLimit 50) and rejected with a TMF 401 in application code. ' +
        'The data endpoints are vendor-style and unauthenticated by design (D8 — a stand-in ' +
        'for a real source-of-truth API; the spec scopes admin protection to the control ' +
        'endpoints only).',
    });

    // DDB3 — PITR off in dev (galaxy-aws-deploy skill). The table holds
    // ephemeral simulator run state (seeded demo records + config/scenario),
    // not durable records.
    Validations.of(stateTable).acknowledge({
      id: 'AwsSolutions-DDB3',
      reason:
        'Point-in-time Recovery is off in dev (galaxy-aws-deploy skill); the table holds ' +
        'ephemeral simulator run state (seeded demo records, run config, scenario), not ' +
        'durable records (design › §8, ADR-0008 shape).',
    });

    const l1Reason =
      'Galaxy standardizes on Python 3.13 (AGENTS.md section 5); AwsSolutions-L1 compares ' +
      'against the latest runtime known to aws-cdk-lib 2.278 (python3.15), which Galaxy ' +
      'does not target.';
    const iam4Reason =
      'The Lambda execution role uses the AWS-managed AWSLambdaBasicExecutionRole policy ' +
      '(CloudWatch Logs write only), the standard minimal Lambda role, plus scoped ' +
      'least-privilege inline statements (design › §8).';
    // IAM5 — the API role's state-table GSI grant `table/<name>/index/*` —
    // the standard DynamoDB GSI grant shape (the listing query on `gsi1`).
    const iam5Reason =
      'One documented wildcard on the API function role: the state-table GSI grant ' +
      'table/<name>/index/* — the standard DynamoDB GSI grant shape (the time-ordered ' +
      'listing query on gsi1, design › §8). The seed role carries no wildcard.';

    for (const fn of [apiFunction, seedFunction]) {
      Validations.of(fn).acknowledge({ id: 'AwsSolutions-L1', reason: l1Reason });
      if (fn.role) {
        Validations.of(fn.role).acknowledge({ id: 'AwsSolutions-IAM4', reason: iam4Reason });
      }
    }
    // IAM5 only where a wildcard grant exists (the API function role).
    if (apiFunction.role) {
      Validations.of(apiFunction.role).acknowledge({ id: 'AwsSolutions-IAM5', reason: iam5Reason });
    }

    // The CDK custom-resources Provider framework Lambda + ServiceRole are
    // aws-cdk-lib internals Galaxy does not control.
    const frameworkReason =
      'CDK custom-resources Provider framework internal (aws-cdk-lib): the framework ' +
      'Lambda runtime, its AWS-managed ServiceRole policy, and its invoke/CloudFormation-' +
      'response policy are set by aws-cdk-lib, not by Galaxy.';
    Validations.of(seedProvider).acknowledge({ id: 'AwsSolutions-L1', reason: frameworkReason });
    Validations.of(seedProvider).acknowledge({ id: 'AwsSolutions-IAM4', reason: frameworkReason });
    Validations.of(seedProvider).acknowledge({ id: 'AwsSolutions-IAM5', reason: frameworkReason });
  }
}