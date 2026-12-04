import * as path from 'node:path';
import * as cdk from 'aws-cdk-lib';
import { HttpMethod } from 'aws-cdk-lib/aws-apigatewayv2';
import { HttpLambdaIntegration } from 'aws-cdk-lib/aws-apigatewayv2-integrations';
import { buildVersion } from './build-version';
import { GalaxyHttpApi } from './constructs/galaxy-http-api';
import { GalaxyPythonFunction } from './constructs/galaxy-python-function';
import type { Construct } from 'constructs';

/**
 * The baseline stack: the smallest possible live workload (design.md HLD
 * Decision 1 and §BaselineStack) — HTTP API → Lambda health handler — and the
 * smoke-test target for the platform.
 *
 * Component-group isolation (spec requirement): this stack deploys the health
 * workload and nothing else. It deliberately does NOT pre-create or reserve any
 * shared foundation (Cognito, event bus, DSQL, DynamoDB arrive in changes 3–4).
 *
 * The health route stays public (unauthenticated) until `add-identity-access`
 * revisits exposure; the single `AwsSolutions-APIG4` nag suppression is
 * acknowledged on the API construct in the app entry (bin/galaxy.ts).
 */
export class BaselineStack extends cdk.Stack {
  /**
   * The health HTTP API construct. Exposed so the app entry can acknowledge
   * the `AwsSolutions-APIG4` suppression on it (design.md §Nag): the health
   * probe is intentionally unauthenticated for this change.
   */
  public readonly healthApi: GalaxyHttpApi;

  /**
   * The health Lambda construct. Exposed so the app entry can acknowledge the
   * `AwsSolutions-IAM4` and `AwsSolutions-L1` suppressions on it (see
   * bin/galaxy.ts): CDK's generated role uses the standard
   * AWSLambdaBasicExecutionRole managed policy, and Galaxy standardizes on
   * Python 3.13 while cdk-nag L1 compares against the latest runtime known to
   * aws-cdk-lib.
   */
  public readonly healthFunction: GalaxyPythonFunction;

  constructor(scope: Construct, id: string, props?: cdk.StackProps) {
    super(scope, id, props);

    // One stack = one component group; the aspect checks this stack-level tag.
    cdk.Tags.of(this).add('component', 'baseline');

    // Health Lambda from the shared Python construct. BUILD_VERSION is resolved
    // at synth time (git describe --always --dirty, fallback 0.0.0-dev).
    // HEALTH_FORCE_FAIL is never set here (threat model TM-02); it is a
    // test-only toggle exercised solely by the service's unit tests.
    this.healthFunction = new GalaxyPythonFunction(this, 'HealthFunction', {
      component: 'baseline',
      entry: path.join(__dirname, '..', '..', 'services', 'health'),
      handler: 'galaxy_health.handler.handler',
      description: 'Galaxy dev baseline health probe',
      environment: { BUILD_VERSION: buildVersion() },
    });
    const fn = this.healthFunction;

    // Health HTTP API from the shared API construct: explicit $default stage
    // with JSON access logs, tighter throttle (50/100) to bound abuse while the
    // endpoint is unauthenticated, and no authorizer (the change-3 seam).
    this.healthApi = new GalaxyHttpApi(this, 'HealthApi', {
      component: 'baseline',
      apiName: 'galaxy-dev-baseline',
      throttle: { rateLimit: 50, burstLimit: 100 },
    });

    // GET /health wired to the Lambda; HttpLambdaIntegration grants
    // lambda:InvokeFunction to API Gateway automatically.
    this.healthApi.api.addRoutes({
      path: '/health',
      methods: [HttpMethod.GET],
      integration: new HttpLambdaIntegration('HealthIntegration', fn),
    });

    new cdk.CfnOutput(this, 'HealthEndpointUrl', {
      value: `${this.healthApi.api.apiEndpoint}/health`,
      description: 'Smoke-test target URL',
    });
  }
}