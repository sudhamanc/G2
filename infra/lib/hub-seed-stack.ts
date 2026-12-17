import * as path from 'node:path';
import * as cdk from 'aws-cdk-lib';
import * as iam from 'aws-cdk-lib/aws-iam';
import * as cr from 'aws-cdk-lib/custom-resources';
import { Duration, Tags, Validations } from 'aws-cdk-lib';
import { GalaxyPythonFunction } from './constructs/galaxy-python-function';
import { bundledContentHash } from './cr-trigger';
import type { Construct } from 'constructs';

/**
 * The hub seed stack (add-integration-hub task 7.2 remainder, D16; board
 * m-0744 red-flag → m-0745 factory arbitration): the `hub_caller` seed custom
 * resource, moved OUT of the IntegrationHub stack into its own standalone
 * stack.
 *
 * **Why a separate stack:** the seed registers inventory-sync as an http-mode
 * caller, which needs cross-stack references to the InventorySync stack
 * (callback URL + receiver-secret ARN — design › §8.1/§8.2, D12). Task 10.3's
 * seam flip sets inventory-sync's `GALAXY_HUB_URL` from the IntegrationHub
 * API's output, which would order InventorySync → IntegrationHub — a cycle
 * with the seed's IntegrationHub → InventorySync reference. Moving the seed
 * here breaks the cycle: the deploy order becomes InventorySync →
 * IntegrationHub → HubSeed (this stack depends on BOTH; `bin/galaxy.ts`
 * wires the stack-level dependency on IntegrationHub, which carries the
 * migrations custom resource that creates the `hub_caller` table).
 *
 * The seed stays idempotent (UPSERT — `ON CONFLICT (component) DO UPDATE`), so
 * a re-deploy keeps the row in sync with the stack outputs. The seed Lambda
 * never handles a secret VALUE: `receiver_secret_arn` is a reference only (the
 * hub's delivery code reads the secret at run time), so its execution role is
 * DSQL-connect-only (design › §8.2).
 */
export interface HubSeedStackProps extends cdk.StackProps {
  /** DSQL cluster endpoint (Foundation) — `GALAXY_DSQL_HOST`. */
  readonly dsqlClusterEndpoint: string;
  /** DSQL cluster ARN (Foundation) — for the `dsql:DbConnect`/`DbConnectAdmin` grants. */
  readonly dsqlClusterArn: string;
  /**
   * The first caller's M2M client id (ComponentIdentities — inventory-sync;
   * the same id the IntegrationHub stack folds into its
   * `GALAXY_HUB_AUDIENCE_CLIENT_IDS` audience gate) — the `hub_caller` seed's
   * `client_id` (design › §3.1/§3.2 step 2).
   */
  readonly hubCallerClientId: string;
  /**
   * The first caller's receiver callback URL (the InventorySync API endpoint +
   * its `callbacks/inventory-sync` route) — the `hub_caller` seed's
   * `callback_url`: the hub's completion delivery POSTs the signed result
   * here (design › §4.4). A cross-stack reference from the InventorySync
   * stack (D12).
   */
  readonly hubCallerCallbackUrl: string;
  /**
   * The first caller's receiver-secret ARN (the InventorySync stack's
   * `galaxy/dev/inventory-sync/callback-hmac`) — the `hub_caller` seed's
   * `receiver_secret_arn` (design › §4.4/D12). A reference only — the seed
   * never reads the secret's value.
   */
  readonly hubCallerReceiverSecretArn: string;
}

export class HubSeedStack extends cdk.Stack {
  constructor(scope: Construct, id: string, props: HubSeedStackProps) {
    super(scope, id, props);

    // One stack = one component group; the aspect checks this stack-level tag.
    // The seed belongs to the integration-hub component (it seeds the hub's
    // `hub_caller` registry table).
    Tags.of(this).add('component', 'integration-hub');

    const region = this.region;

    // ------------------------------------------------- hub_caller seed (CR)
    // The `hub_caller` seed registers inventory-sync as an http-mode caller
    // (D16 coordination point — wired after change/add-inventory-sync merged):
    //   { component: 'inventory-sync', client_id: <its M2M client id>,
    //     mode: 'http', callback_url: <InventorySync API endpoint + its
    //     callbacks/inventory-sync route>, receiver_secret_arn: <the
    //     InventorySync stack's galaxy/dev/inventory-sync/callback-hmac>,
    //     enabled: true }
    // The client id comes from ComponentIdentities; the callback URL and the
    // receiver-secret ARN are cross-stack references from the InventorySync
    // stack (design › §8.1/§8.2, D12). The seed Lambda upserts the row
    // (ON CONFLICT (component) DO UPDATE), so a re-deploy keeps it in sync
    // with the stack outputs. Change 6 adds the orchestration durable row
    // (additive seed + grant edit).
    //
    // Ordering: the `hub_caller` table is created by the IntegrationHub
    // stack's migrations custom resource. This stack carries a stack-level
    // dependency on IntegrationHub (wired in `bin/galaxy.ts` via
    // `addStackDependency`), so the migrations CR completes before this stack
    // deploys — the cross-stack replacement for the in-stack
    // `seedResource.node.addDependency(migrationResource)` the seed used to
    // carry inside the IntegrationHub stack.
    const seedFunction = new GalaxyPythonFunction(this, 'HubCallerSeedFunction', {
      component: 'integration-hub',
      entry: path.join(__dirname, '..', 'lambda', 'integration-hub-seed'),
      handler: 'galaxy_integration_hub_seed.handler.lambda_handler',
      description: 'Galaxy integration-hub hub_caller seed custom resource (add-integration-hub)',
      timeout: Duration.minutes(5),
      environment: {
        GALAXY_DSQL_HOST: props.dsqlClusterEndpoint,
        GALAXY_DSQL_REGION: region,
        GALAXY_DSQL_USER: 'admin',
        GALAXY_HUB_CALLER_COMPONENT: 'inventory-sync',
        GALAXY_HUB_CALLER_CLIENT_ID: props.hubCallerClientId,
        GALAXY_HUB_CALLER_MODE: 'http',
        GALAXY_HUB_CALLER_CALLBACK_URL: props.hubCallerCallbackUrl,
        GALAXY_HUB_CALLER_RECEIVER_SECRET_ARN: props.hubCallerReceiverSecretArn,
      },
      policyStatements: [
        // DSQL write on the shared cluster ONLY (the seed inserts/updates one
        // `hub_caller` row — design › §8.2: no Secrets Manager, no DynamoDB,
        // no VP, no queues; the receiver-secret ARN is a reference, never a
        // secret value). ICA-12: the `admin` role requires DbConnectAdmin.
        new iam.PolicyStatement({
          actions: ['dsql:DbConnect', 'dsql:DbConnectAdmin'],
          resources: [props.dsqlClusterArn],
        }),
      ],
    });
    const seedProvider = new cr.Provider(this, 'HubCallerSeedProvider', {
      onEventHandler: seedFunction,
    });
    new cdk.CustomResource(this, 'HubCallerSeed', {
      serviceToken: seedProvider.serviceToken,
      resourceType: 'Custom::GalaxyIntegrationHubCallerSeed',
      // Content trigger (board m-2078): the hash of the bundled seed set (the
      // Lambda's shipped `src/`). CFN re-invokes a custom resource only on a
      // PROPERTY change, never on a Lambda-code-only update, so without this the
      // CR would not re-run when a change adds seed data. The handler is
      // idempotent (get-or-create; an existing item is never overwritten).
      properties: { contentHash: bundledContentHash(seedFunction.entry) },
    });

    // ---------------------------------------------------------- acknowledgments
    // Documented cdk-nag suppressions (written reasons) — the same set the
    // IntegrationHub stack carried for this seed before the m-0745 move.

    // L1 — Galaxy standardizes on Python 3.13 (AGENTS.md §5); AwsSolutions-L1
    // compares against the latest runtime known to aws-cdk-lib 2.278
    // (python3.15), which Galaxy does not target.
    Validations.of(seedFunction).acknowledge({
      id: 'AwsSolutions-L1',
      reason:
        'Galaxy standardizes on Python 3.13 (AGENTS.md section 5); AwsSolutions-L1 compares ' +
        'against the latest runtime known to aws-cdk-lib 2.278 (python3.15), which Galaxy does ' +
        'not target.',
    });
    // IAM4 — the execution role carries the standard AWS-managed CloudWatch
    // Logs policy (AWSLambdaBasicExecutionRole) plus the scoped DSQL-connect
    // inline statement (design › §8.2).
    if (seedFunction.role) {
      Validations.of(seedFunction.role).acknowledge({
        id: 'AwsSolutions-IAM4',
        reason:
          'The Lambda execution role uses the AWS-managed AWSLambdaBasicExecutionRole policy ' +
          '(CloudWatch Logs write only), the standard minimal Lambda role, plus the scoped ' +
          'DSQL-connect inline statement (design › §8.2).',
      });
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
    Validations.of(seedProvider).acknowledge({ id: 'AwsSolutions-L1', reason: frameworkReason });
    Validations.of(seedProvider).acknowledge({ id: 'AwsSolutions-IAM4', reason: frameworkReason });
    Validations.of(seedProvider).acknowledge({ id: 'AwsSolutions-IAM5', reason: frameworkReason });
  }
}