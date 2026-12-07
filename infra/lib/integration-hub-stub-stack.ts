import * as path from 'node:path';
import * as cdk from 'aws-cdk-lib';
import * as iam from 'aws-cdk-lib/aws-iam';
import * as secretsmanager from 'aws-cdk-lib/aws-secretsmanager';
import { HttpMethod } from 'aws-cdk-lib/aws-apigatewayv2';
import { HttpLambdaIntegration } from 'aws-cdk-lib/aws-apigatewayv2-integrations';
import { CfnOutput, Duration, RemovalPolicy, Tags, Validations } from 'aws-cdk-lib';
import { GalaxyHttpApi } from './constructs/galaxy-http-api';
import { GalaxyPythonFunction } from './constructs/galaxy-python-function';
import type { Construct } from 'constructs';

/**
 * The integration-hub STUB stack (add-integration-hub task 7.3; design D15,
 * ADR-0008 pattern 3 — test-scoped): a minimal contract-conformant stub target
 * that behaves like a vendor fulfillment system, so the real-AWS integration
 * suite and the demo run before the change-8 simulators land. One Lambda + one
 * HTTP API: `POST /services/activations` (accept → `202 {activationId}`, then
 * callback to the hub's receiver with a valid HMAC), `GET
 * /services/activations/{id}` (status `pending` → `completed`) and `GET
 * /health`; scenario controls come from request headers (`X-Stub-Scenario`,
 * `X-Stub-Callback-Delay-Ms`, `X-Stub-Latency-Ms`) and a deterministic seed
 * env.
 *
 * Its registry callback secret lives in the HUB-MANAGED namespace
 * `galaxy/dev/integration-hub/registry/<stub-systemId>/callback-hmac` (created
 * here, empty — an operator sets the real value), so the hub router's existing
 * registry-namespace `GetSecretValue` grant already covers it: **no
 * cross-component IAM grants**. The stub Lambda reads only its own secret.
 *
 * **Retirement:** test-scoped infrastructure — retired or absorbed when the
 * change-8 Cosmos/OSO simulators land (design › Migration Plan step 6).
 *
 * **Wiring status:** WIRED (task 7.3 completion). The stub target service
 * `services/integration-hub-stub` (backend-developer's task 6.1) has landed,
 * so this stack is wired into `bin/galaxy.ts` after IntegrationHubStack
 * (`hubApiEndpoint` = the hub's API endpoint; deploy order IntegrationHub →
 * IntegrationHubStub). The jest stack test auto-activated with the service
 * landing.
 */
export interface IntegrationHubStubStackProps extends cdk.StackProps {
  /**
   * The IntegrationHub HTTP API endpoint (no trailing path) — the stub signs
   * its callbacks to `${hubApiEndpoint}/callbacks/${STUB_SYSTEM_ID}` (design
   * D15: the stub calls back to the hub's receiver with a valid HMAC).
   */
  readonly hubApiEndpoint: string;
}

/**
 * The stub's registry system id. The stub target is registered in the hub
 * registry under this id (at runtime, via the management API); its callback
 * secret lives at
 * `galaxy/dev/integration-hub/registry/${STUB_SYSTEM_ID}/callback-hmac`.
 */
const STUB_SYSTEM_ID = 'integration-hub-stub';
/** The stub's registry callback secret name (hub-managed namespace, D12). */
const STUB_CALLBACK_SECRET_NAME = `galaxy/dev/integration-hub/registry/${STUB_SYSTEM_ID}/callback-hmac`;

export class IntegrationHubStubStack extends cdk.Stack {
  constructor(scope: Construct, id: string, props: IntegrationHubStubStackProps) {
    super(scope, id, props);

    // One stack = one component group; the aspect checks this stack-level tag.
    Tags.of(this).add('component', 'integration-hub-stub');

    const region = this.region;
    const account = this.account;

    // --------------------------------------------- registry callback secret
    // The stub's registry callback secret, in the HUB-MANAGED namespace (D12):
    // the stub signs its callbacks to the hub with it; the hub router verifies
    // them. Created EMPTY (galaxy-aws-deploy skill: secrets are created empty
    // or with placeholders; an operator sets the real value through Studio or
    // the console — never a value in code). The hub router's registry-namespace
    // `GetSecretValue` grant already covers this ARN, so no cross-component
    // grant is needed.
    const callbackSecret = new secretsmanager.Secret(this, 'StubCallbackSecret', {
      secretName: STUB_CALLBACK_SECRET_NAME,
      removalPolicy: RemovalPolicy.DESTROY,
    });

    // --------------------------------------------------------- stub Lambda
    // The stub target (design D15). Scenario controls are request headers; the
    // deterministic seed env makes activation ids / timing reproducible.
    const stubFunction = new GalaxyPythonFunction(this, 'StubFunction', {
      component: 'integration-hub-stub',
      entry: path.join(__dirname, '..', '..', 'services', 'integration-hub-stub'),
      handler: 'integration_hub_stub.handler.handler',
      description: 'Galaxy integration-hub stub target (add-integration-hub D15, test-scoped)',
      timeout: Duration.seconds(30),
      environment: {
        // The hub callback receiver URL the stub signs its callbacks to.
        GALAXY_HUB_CALLBACK_URL: `${props.hubApiEndpoint}/callbacks/${STUB_SYSTEM_ID}`,
        // The stub's registry callback secret (read at run time to sign; never
        // an env var value).
        GALAXY_STUB_CALLBACK_SECRET_ARN: callbackSecret.secretArn,
        // Deterministic seed (design D15) — reproducible activation ids/timing.
        GALAXY_STUB_SEED: 'galaxy-integration-hub-stub',
      },
      policyStatements: [
        // The stub's OWN registry callback secret only (no cross-component
        // grants — design D15/§8.2). The trailing wildcard covers the Secrets
        // Manager random suffix.
        new iam.PolicyStatement({
          actions: ['secretsmanager:GetSecretValue'],
          resources: [
            `arn:aws:secretsmanager:${region}:${account}:secret:${STUB_CALLBACK_SECRET_NAME}*`,
          ],
        }),
      ],
    });

    // ------------------------------------------------------- stub HTTP API
    // The stub's vendor-like API. The authorizer seam is UNSET: the hub calls
    // the stub with the registry entry's auth config (the stub is an external-
    // system stand-in, not a user-facing API). The stage throttle is explicit
    // (rate 100 / burst 50, the delivered default).
    const stubApi = new GalaxyHttpApi(this, 'StubApi', {
      component: 'integration-hub-stub',
      apiName: 'galaxy-dev-integration-hub-stub',
      description: 'Galaxy integration-hub stub target (test-scoped, D15)',
      throttle: { rateLimit: 100, burstLimit: 50 },
    });

    const integration = new HttpLambdaIntegration('StubIntegration', stubFunction);
    stubApi.api.addRoutes({
      path: '/services/activations',
      methods: [HttpMethod.POST],
      integration,
    });
    stubApi.api.addRoutes({
      path: '/services/activations/{id}',
      methods: [HttpMethod.GET],
      integration,
    });
    stubApi.api.addRoutes({ path: '/health', methods: [HttpMethod.GET], integration });

    // ---------------------------------------------------------------- outputs
    new CfnOutput(this, 'ApiEndpoint', {
      value: stubApi.api.apiEndpoint,
      description: 'Stub target HTTP API endpoint (the registry entry baseUrl)',
    });
    new CfnOutput(this, 'CallbackSecretArn', {
      value: callbackSecret.secretArn,
      description: 'Stub registry callback secret ARN (the registry entry callback.secretArn)',
    });
    new CfnOutput(this, 'StubSystemId', {
      value: STUB_SYSTEM_ID,
      description: 'The stub system id to register in the hub registry',
    });

    // ---------------------------------------------------------- acknowledgments
    // APIG4 — the stub API is intentionally unauthenticated at the gateway: it
    // stands in for an external vendor system and is called by the hub with the
    // registry entry's auth config (design D15). Unauthenticated requests are
    // throttled at the stage (100/50) and carry no data.
    Validations.of(stubApi).acknowledge({
      id: 'AwsSolutions-APIG4',
      reason:
        'The stub target stands in for an external vendor system (design D15) and is called by ' +
        'the hub with the registry entry auth config; the gateway authorizer seam is ' +
        'deliberately unset. Unauthenticated requests are throttled at the stage (rateLimit 100 ' +
        '/ burstLimit 50) and carry no data.',
    });

    // SMG4 — automatic rotation is not scheduled on the stub's callback
    // secret. It is a test-scoped placeholder (created EMPTY per the
    // galaxy-aws-deploy skill; an operator sets the real value through
    // Studio or the console), and the whole stub stack is retired or
    // absorbed when the change-8 Cosmos/OSO simulators land — a rotation
    // Lambda + its schedule would be permanent infrastructure for a
    // temporary secret.
    Validations.of(callbackSecret).acknowledge({
      id: 'AwsSolutions-SMG4',
      reason:
        'Test-scoped placeholder secret (created empty; an operator sets the real value through ' +
        'Studio or the console — galaxy-aws-deploy skill). The stub stack is retired or absorbed ' +
        'when the change-8 Cosmos/OSO simulators land (design › Migration Plan step 6), so a ' +
        'rotation Lambda + schedule would be permanent infrastructure for a temporary secret.',
    });

    // L1 — Galaxy standardizes on Python 3.13 (AGENTS.md §5); AwsSolutions-L1
    // compares against the latest runtime known to aws-cdk-lib 2.278
    // (python3.15), which Galaxy does not target.
    Validations.of(stubFunction).acknowledge({
      id: 'AwsSolutions-L1',
      reason:
        'Galaxy standardizes on Python 3.13 (AGENTS.md section 5); AwsSolutions-L1 compares ' +
        'against the latest runtime known to aws-cdk-lib 2.278 (python3.15), which Galaxy does ' +
        'not target.',
    });
    // IAM4 — the execution role carries the standard AWS-managed CloudWatch
    // Logs policy (AWSLambdaBasicExecutionRole) plus the scoped secret grant.
    if (stubFunction.role) {
      Validations.of(stubFunction.role).acknowledge({
        id: 'AwsSolutions-IAM4',
        reason:
          'The Lambda execution role uses the AWS-managed AWSLambdaBasicExecutionRole policy ' +
          '(CloudWatch Logs write only), the standard minimal Lambda role, plus the scoped ' +
          'secret grant (design D15).',
      });
      // IAM5 — the secret grant uses a trailing wildcard (Secrets Manager ARNs
      // carry a random suffix), confined to the stub's own callback secret path.
      Validations.of(stubFunction.role).acknowledge({
        id: 'AwsSolutions-IAM5',
        reason:
          'Secrets Manager appends a random suffix to secret ARNs, so the grant uses a trailing ' +
          'wildcard; it is confined to the stub own registry callback secret path ' +
          '(galaxy/dev/integration-hub/registry/integration-hub-stub/callback-hmac).',
      });
    }
  }
}