import { CfnOutput, RemovalPolicy, type StackProps, Stack, Tags, Validations } from 'aws-cdk-lib';
import { CfnCluster } from 'aws-cdk-lib/aws-dsql';
import * as dynamodb from 'aws-cdk-lib/aws-dynamodb';
import type { Construct } from 'constructs';

/**
 * The platform's first shared data infrastructure (design › Decision 7 / CDK
 * construct design — `Galaxy-dev-Foundation`): one Aurora DSQL cluster and the
 * shared idempotency DynamoDB table.
 *
 * One shared DSQL cluster serves all component groups (tables namespaced per
 * component, per the py-common ownership convention); DSQL is usage-based so
 * the cluster idles near zero. The idempotency table is the one table
 * py-common's `Idempotency-Key` support needs and the first change to deploy
 * idempotent commands.
 *
 * Idle cost ≈ $0: DSQL is usage-based (ACU-seconds); DynamoDB is on-demand
 * (`PAY_PER_REQUEST`). No hourly-charged resource (AGENTS.md §5).
 */
export class FoundationStack extends Stack {
  /**
   * The Aurora DSQL cluster (L1 `CfnCluster`). Single-Region, deletion
   * protection **off** in dev (design › CDK construct design). Its `Endpoint`
   * (`attrEndpoint`) becomes `GALAXY_DSQL_HOST` on every data-accessing Lambda.
   */
  public readonly cluster: CfnCluster;

  /**
   * The shared idempotency DynamoDB table `galaxy-idempotency` — on-demand,
   * PK `id` (the principal-scoped effective key), TTL attribute `expiration`
   * (Powertools-managed, 24 h).
   */
  public readonly idempotencyTable: dynamodb.Table;

  constructor(scope: Construct, id: string, props?: StackProps) {
    super(scope, id, props);

    // One stack = one component group; the aspect checks this stack-level tag.
    Tags.of(this).add('component', 'foundation');

    // Aurora DSQL cluster — L1 CfnCluster (aws-cdk-lib 2.278.0, stable; verified
    // in task 1.5 / dsql-synth.test.ts). Single-Region (no MultiRegionProperties),
    // deletion protection OFF in dev so `cdk destroy` cleans up (AGENTS.md §5 /
    // galaxy-aws-deploy skill). CFN waits for the cluster to reach ACTIVE.
    this.cluster = new CfnCluster(this, 'GalaxyDsqlCluster', {
      deletionProtectionEnabled: false,
    });

    // Shared idempotency table (design › CDK construct design). On-demand
    // billing, PK `id`, TTL `expiration`. DESTROY in dev so teardown leaves
    // nothing behind (galaxy-aws-deploy skill).
    this.idempotencyTable = new dynamodb.Table(this, 'IdempotencyTable', {
      tableName: 'galaxy-idempotency',
      billingMode: dynamodb.BillingMode.PAY_PER_REQUEST,
      partitionKey: { name: 'id', type: dynamodb.AttributeType.STRING },
      timeToLiveAttribute: 'expiration',
      removalPolicy: RemovalPolicy.DESTROY,
    });

    // Acknowledged suppression (written reason): Point-in-time Recovery is off in
    // dev (galaxy-aws-deploy skill / design: DynamoDB PITR off in dev). The table
    // holds ephemeral idempotency records (24 h TTL), not durable data.
    Validations.of(this.idempotencyTable).acknowledge({
      id: 'AwsSolutions-DDB3',
      reason:
        'Point-in-time Recovery is off in dev (design: DynamoDB PITR off in dev); the ' +
        'shared idempotency table holds ephemeral 24 h-TTL records, not durable data.',
    });

    // The cluster Endpoint is the GALAXY_DSQL_HOST for every data-accessing
    // Lambda (design › Configuration). Exported for the Identity stack and the
    // deploy/smoke tooling.
    new CfnOutput(this, 'DsqlClusterEndpoint', {
      value: this.cluster.attrEndpoint,
      description: 'Aurora DSQL cluster endpoint (GALAXY_DSQL_HOST)',
    });

    new CfnOutput(this, 'IdempotencyTableName', {
      value: this.idempotencyTable.tableName,
      description: 'Shared idempotency DynamoDB table (IDEMPOTENCY_TABLE_NAME)',
    });
  }
}