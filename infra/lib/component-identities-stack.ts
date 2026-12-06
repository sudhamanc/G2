import * as path from 'node:path';
import * as cdk from 'aws-cdk-lib';
import * as iam from 'aws-cdk-lib/aws-iam';
import * as cr from 'aws-cdk-lib/custom-resources';
import { CfnOutput, Duration, Fn, Tags, Validations } from 'aws-cdk-lib';
import { GalaxyPythonFunction } from './constructs/galaxy-python-function';
import type { Construct } from 'constructs';

/**
 * The component-identities stack (ADR-0004, amending ADR-0003;
 * add-product-catalog deploy-fix): the **publisher-identity registry**. It
 * breaks the EventHub↔ProductCatalog M2M cycle (board m-0076): the hub's
 * `GALAXY_AUTH_AUDIENCE` must list every component publisher's dedicated M2M
 * client id, but a component stack cannot be a dependency of the hub it
 * publishes to (ProductCatalog already depends on EventHub for
 * `hubPublishUrl`). This stack is deployed AFTER Identity and BEFORE
 * EventHub, depends only on Identity (user pool id/arn), and provisions each
 * publishing component's dedicated confidential M2M client — reusing the
 * delivered `infra/lambda/m2m-provisioner` asset (get-or-create by client
 * name) — and exposes the component→client-id map.
 *
 * Deploy order: Foundation → Identity → **ComponentIdentities** → EventHub →
 * ProductCatalog. The dependency graph is acyclic:
 * `ComponentIdentities → Identity`; `EventHub → {Identity, ComponentIdentities}`;
 * `ProductCatalog → {Identity, ComponentIdentities, EventHub}`.
 *
 * The dedicated-client security model of ADR-0003 is PRESERVED: each component
 * still gets its own confidential client, its secret is written straight to
 * Secrets Manager (never CFN state/outputs/logs — the provisioner returns only
 * the client id), and the Cedar `sourceComponent` binding stays with the
 * component's own stack (this stack is a pure client-identity registry; it does
 * not need to know `sourceComponent`).
 *
 * **Migration (no duplication, no regeneration):** the provisioner is
 * get-or-create by client name and its secret step is idempotent (describe →
 * no-op if present). Provisioning with the SAME ClientName/SecretName as the
 * already-deployed `Custom::GalaxyProductCatalogM2MClient` ADOPTS the existing
 * client (`2mkkg96kbb5eg0o7rdls3mfvk2`) and its secret — no duplicate client,
 * no secret regeneration, no downtime. Removing the catalog's old custom
 * resource does NOT delete them (the provisioner's Delete is a no-op by design,
 * TM-06/T-21); the teardown runbook removes client + secret explicitly.
 *
 * Adding a future publisher (product-ordering, service-ordering, orchestration,
 * …) is one additive entry in {@link PUBLISHER_REGISTRY} + its own stack
 * consuming the client id — no cycle, no split of its stack, no touching
 * Identity.
 */
export interface ComponentIdentitiesStackProps extends cdk.StackProps {
  /** The Cognito user pool id (Identity) — the provisioner's UserPoolId. */
  readonly userPoolId: string;
  /** The Cognito user pool ARN (Identity) — IAM scope for the provisioner. */
  readonly userPoolArn: string;
}

/** One publishing component's M2M publisher identity (ADR-0004 registry). */
export interface PublisherEntry {
  /** The component that publishes (its `sourceComponent` binding value). */
  readonly component: string;
  /** The confidential Cognito client name (get-or-create key). */
  readonly clientName: string;
  /** The Secrets Manager secret path (secret written straight there). */
  readonly secretName: string;
}

/**
 * The publisher-identity registry — initially one entry (product-catalog).
 * Future publishers add one entry here; nothing else in this stack changes.
 */
const PUBLISHER_REGISTRY: readonly PublisherEntry[] = [
  {
    component: 'product-catalog',
    clientName: 'galaxy-dev-product-catalog-m2m',
    secretName: 'galaxy/dev/product-catalog/m2m-client-secret',
  },
  // add-service-catalog (task 6.1; design › D8): one additive registry entry.
  // Its client id joins the hub's GALAXY_AUTH_AUDIENCE automatically (the
  // componentM2mClientIdList below is derived from the whole registry).
  {
    component: 'service-catalog',
    clientName: 'galaxy-dev-service-catalog-m2m',
    secretName: 'galaxy/dev/service-catalog/m2m-client-secret',
  },
];

export class ComponentIdentitiesStack extends cdk.Stack {
  /**
   * component → client id map (deploy-time tokens; CFN resolves them).
   * Consumed by the component stacks (each reads its own entry) and rendered
   * as the `PublisherClientIds` output.
   */
  public readonly clientIds: Record<string, string>;
  /**
   * The comma-joined client-id list, folded into the hub's
   * `GALAXY_AUTH_AUDIENCE` by EventHub (the m-0076 fix).
   */
  public readonly componentM2mClientIdList: string;
  /** The product-catalog publisher client id (consumed by ProductCatalog). */
  public readonly productCatalogClientId: string;
  /** The service-catalog publisher client id (consumed by ServiceCatalog). */
  public readonly serviceCatalogClientId: string;

  constructor(scope: Construct, id: string, props: ComponentIdentitiesStackProps) {
    super(scope, id, props);

    // One stack = one component group; the aspect checks this stack-level tag.
    Tags.of(this).add('component', 'component-identities');

    const region = this.region;
    const account = this.account;

    // ------------------------------------------------- M2M provisioner (CR)
    // ONE provisioner function + provider for the whole registry (the
    // delivered m2m-provisioner asset, get-or-create by client name). Each
    // registry entry gets its own CustomResource; the function's IAM covers
    // every registry secret path. The secret is written straight to Secrets
    // Manager and only the client id is returned to CloudFormation (TM-06/T-9).
    const provisionerFunction = new GalaxyPythonFunction(this, 'M2MProvisionerFunction', {
      component: 'component-identities',
      entry: path.join(__dirname, '..', 'lambda', 'm2m-provisioner'),
      handler: 'galaxy_m2m_provisioner.handler.lambda_handler',
      description:
        'Galaxy component M2M publisher-identity provisioning custom resource (ADR-0004)',
      timeout: Duration.minutes(2),
      policyStatements: [
        new iam.PolicyStatement({
          actions: [
            'cognito-idp:CreateUserPoolClient',
            'cognito-idp:DescribeUserPoolClient',
            'cognito-idp:ListUserPoolClients',
          ],
          resources: [props.userPoolArn],
        }),
        new iam.PolicyStatement({
          actions: [
            'secretsmanager:CreateSecret',
            'secretsmanager:PutSecretValue',
            'secretsmanager:DescribeSecret',
          ],
          // Scoped to the registry's secret paths (the wildcard is confined to
          // each registry entry's path — Secrets Manager ARNs carry a random
          // suffix).
          resources: PUBLISHER_REGISTRY.map(
            (entry) =>
              `arn:aws:secretsmanager:${region}:${account}:secret:${entry.secretName}*`,
          ),
        }),
      ],
    });
    const provisionerProvider = new cr.Provider(this, 'M2MProvider', {
      onEventHandler: provisionerFunction,
    });

    // ------------------------------------------------- registry entries (CRs)
    this.clientIds = {};
    for (const entry of PUBLISHER_REGISTRY) {
      const clientResource = new cdk.CustomResource(
        this,
        `M2MClient-${entry.component}`,
        {
          serviceToken: provisionerProvider.serviceToken,
          resourceType: 'Custom::GalaxyComponentM2MClient',
          properties: {
            UserPoolId: props.userPoolId,
            ClientName: entry.clientName,
            SecretName: entry.secretName,
          },
        },
      );
      this.clientIds[entry.component] = clientResource.getAttString('ClientId');
    }

    this.productCatalogClientId = this.clientIds['product-catalog'];
    this.serviceCatalogClientId = this.clientIds['service-catalog'];
    this.componentM2mClientIdList = Fn.join(
      ',',
      PUBLISHER_REGISTRY.map((entry) => this.clientIds[entry.component]),
    );

    // ---------------------------------------------------------------- outputs
    // The component→client-id map (rendered as a JSON string — each client id
    // is a deploy-time token, so the map is assembled by interpolating the
    // tokens into the JSON structure; CFN resolves it at deploy) and the
    // comma-joined list (EventHub's audience). The component stacks consume
    // their own entry from `clientIds` directly.
    const publisherClientIdsJson = `{${PUBLISHER_REGISTRY.map(
      (entry) => `"${entry.component}":"${this.clientIds[entry.component]}"`,
    ).join(',')}}`;
    new CfnOutput(this, 'PublisherClientIds', {
      value: publisherClientIdsJson,
      description: 'component → M2M publisher client id map (ADR-0004 registry)',
    });
    new CfnOutput(this, 'ComponentM2mClientIdList', {
      value: this.componentM2mClientIdList,
      description: 'Comma-joined component M2M client ids (EventHub GALAXY_AUTH_AUDIENCE)',
    });

    // ---------------------------------------------------------- acknowledgments
    // Documented cdk-nag suppressions (written reasons), matching the identity
    // stack's provisioner acknowledgments.

    // L1 — Galaxy standardizes on Python 3.13 (AGENTS.md §5); AwsSolutions-L1
    // compares against the latest runtime known to aws-cdk-lib 2.278
    // (python3.15), which Galaxy does not target.
    const l1Reason =
      'Galaxy standardizes on Python 3.13 (AGENTS.md section 5); AwsSolutions-L1 compares ' +
      'against the latest runtime known to aws-cdk-lib 2.278 (python3.15), which Galaxy ' +
      'does not target.';
    // IAM4 — the execution role carries the standard AWS-managed CloudWatch Logs
    // policy (AWSLambdaBasicExecutionRole) plus scoped least-privilege inline
    // statements (ADR-0004).
    const iam4Reason =
      'The Lambda execution role uses the AWS-managed AWSLambdaBasicExecutionRole policy ' +
      '(CloudWatch Logs write only), the standard minimal Lambda role, plus scoped ' +
      'least-privilege inline statements (ADR-0004).';
    // IAM5 — the secret-path grants use a trailing wildcard (Secrets Manager
    // ARNs carry a random suffix), confined to the registry's secret paths.
    const iam5Reason =
      'Secrets Manager appends a random suffix to secret ARNs, so the secret-path grants ' +
      'use a trailing wildcard; the wildcard is confined to the ADR-0004 registry secret ' +
      'paths (galaxy/dev/<component>/m2m-client-secret).';

    Validations.of(provisionerFunction).acknowledge({ id: 'AwsSolutions-L1', reason: l1Reason });
    if (provisionerFunction.role) {
      Validations.of(provisionerFunction.role).acknowledge({ id: 'AwsSolutions-IAM4', reason: iam4Reason });
      Validations.of(provisionerFunction.role).acknowledge({ id: 'AwsSolutions-IAM5', reason: iam5Reason });
    }

    // The CDK custom-resources Provider framework Lambda + ServiceRole are
    // aws-cdk-lib internals Galaxy does not control.
    const frameworkReason =
      'CDK custom-resources Provider framework internal (aws-cdk-lib): the framework ' +
      'Lambda runtime, its AWS-managed ServiceRole policy, and its invoke/CloudFormation-' +
      'response policy are set by aws-cdk-lib, not by Galaxy.';
    Validations.of(provisionerProvider).acknowledge({ id: 'AwsSolutions-L1', reason: frameworkReason });
    Validations.of(provisionerProvider).acknowledge({ id: 'AwsSolutions-IAM4', reason: frameworkReason });
    Validations.of(provisionerProvider).acknowledge({ id: 'AwsSolutions-IAM5', reason: frameworkReason });
  }
}