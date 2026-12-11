import * as fs from 'node:fs';
import * as os from 'node:os';
import * as path from 'node:path';
import * as cdk from 'aws-cdk-lib';
import { Match, Template } from 'aws-cdk-lib/assertions';
import * as apigwv2 from 'aws-cdk-lib/aws-apigatewayv2';
import { HttpLambdaIntegration } from 'aws-cdk-lib/aws-apigatewayv2-integrations';
import * as lambda from 'aws-cdk-lib/aws-lambda';
import { GalaxyHttpApi } from '../lib/constructs/galaxy-http-api';
import { GalaxyPythonFunction } from '../lib/constructs/galaxy-python-function';

/**
 * Construct tests for the two shared baseline constructs (task 3.2 of
 * add-platform-baseline). Each test synths a throwaway stack and asserts the
 * rendered CloudFormation template.
 *
 * GalaxyPythonFunction tests run the real `uv` local bundling path against the
 * dependency-free fixture service (offline-safe: empty requirements, manylinux
 * aarch64 target).
 */

const FIXTURE_SERVICE = path.join(__dirname, 'fixtures', 'fixture-service');

function synthStack(build: (stack: cdk.Stack) => void): Template {
  const app = new cdk.App({
    outdir: fs.mkdtempSync(path.join(os.tmpdir(), 'galaxy-construct-test-')),
  });
  cdk.Tags.of(app).add('project', 'galaxy');
  cdk.Tags.of(app).add('env', 'dev');
  const stack = new cdk.Stack(app, 'Galaxy-dev-ConstructTest', {
    env: { account: '123456789012', region: 'us-east-2' },
  });
  build(stack);
  return Template.fromStack(stack);
}

describe('GalaxyHttpApi', () => {
  test('creates an explicit $default stage with JSON access logs (14-day retention) and default throttling', () => {
    const template = synthStack((stack) => {
      new GalaxyHttpApi(stack, 'Api', {
        component: 'baseline',
        apiName: 'galaxy-dev-health',
      });
    });

    // Exactly one stage: createDefaultStage:false plus the explicit $default.
    template.resourceCountIs('AWS::ApiGatewayV2::Stage', 1);
    template.hasResourceProperties('AWS::ApiGatewayV2::Stage', {
      StageName: '$default',
      AutoDeploy: true,
      // HttpStage.throttle renders as DefaultRouteSettings throttling.
      DefaultRouteSettings: {
        ThrottlingRateLimit: 100,
        ThrottlingBurstLimit: 50,
      },
      AccessLogSettings: {
        Format: Match.stringLikeRegexp('requestId'),
      },
    });

    // Access logs go to a dedicated log group with 14-day retention.
    template.hasResourceProperties('AWS::Logs::LogGroup', { RetentionInDays: 14 });
  });

  test('applies custom stage throttling', () => {
    const template = synthStack((stack) => {
      new GalaxyHttpApi(stack, 'Api', {
        component: 'baseline',
        apiName: 'galaxy-dev-health',
        throttle: { rateLimit: 50, burstLimit: 100 },
      });
    });

    template.hasResourceProperties('AWS::ApiGatewayV2::Stage', {
      DefaultRouteSettings: {
        ThrottlingRateLimit: 50,
        ThrottlingBurstLimit: 100,
      },
    });
  });

  test('attaches a JWT authorizer when the seam is configured and a route uses it', () => {
    const template = synthStack((stack) => {
      const api = new GalaxyHttpApi(stack, 'Api', {
        component: 'baseline',
        apiName: 'galaxy-dev-health',
        authorizer: {
          jwtIssuer: 'https://example.auth.us-east-2.amazoncognito.com',
          jwtAudience: ['galaxy-api'],
        },
      });
      // The authorizer is lazy: it materialises when a route binds it.
      const fn = new lambda.Function(stack, 'RouteFn', {
        runtime: lambda.Runtime.NODEJS_20_X,
        handler: 'index.handler',
        code: lambda.Code.fromInline('exports.handler = async () => ({});'),
      });
      api.api.addRoutes({
        path: '/protected',
        methods: [apigwv2.HttpMethod.GET],
        integration: new HttpLambdaIntegration('RouteIntegration', fn),
      });
    });

    template.hasResourceProperties('AWS::ApiGatewayV2::Authorizer', {
      AuthorizerType: 'JWT',
      JwtConfiguration: {
        Issuer: 'https://example.auth.us-east-2.amazoncognito.com',
        Audience: ['galaxy-api'],
      },
    });
    // The route is wired to the authorizer.
    template.hasResourceProperties('AWS::ApiGatewayV2::Route', {
      RouteKey: 'GET /protected',
      AuthorizerId: Match.anyValue(),
    });
  });

  test('creates no authorizer when the seam is omitted (unauthenticated baseline)', () => {
    const template = synthStack((stack) => {
      new GalaxyHttpApi(stack, 'Api', {
        component: 'baseline',
        apiName: 'galaxy-dev-health',
      });
    });

    template.resourceCountIs('AWS::ApiGatewayV2::Authorizer', 0);
  });

  test('applies per-route throttling via the L1 stage RouteSettings (add-integration-hub F-07)', () => {
    const template = synthStack((stack) => {
      new GalaxyHttpApi(stack, 'Api', {
        component: 'integration-hub',
        apiName: 'galaxy-dev-integration-hub',
        throttle: { rateLimit: 100, burstLimit: 200 },
        routeThrottles: {
          'POST /invoke': { rateLimit: 50, burstLimit: 100 },
          'POST /callbacks/{systemId}': { rateLimit: 20, burstLimit: 40 },
        },
      });
    });

    // Exactly one $default stage carrying both the stage default and the
    // per-route RouteSettings (the L1 path).
    template.resourceCountIs('AWS::ApiGatewayV2::Stage', 1);
    template.hasResourceProperties('AWS::ApiGatewayV2::Stage', {
      StageName: '$default',
      AutoDeploy: true,
      DefaultRouteSettings: {
        ThrottlingRateLimit: 100,
        ThrottlingBurstLimit: 200,
      },
      RouteSettings: {
        'POST /invoke': { ThrottlingRateLimit: 50, ThrottlingBurstLimit: 100 },
        'POST /callbacks/{systemId}': { ThrottlingRateLimit: 20, ThrottlingBurstLimit: 40 },
      },
      AccessLogSettings: {
        Format: Match.stringLikeRegexp('requestId'),
      },
    });
    // Access logs still go to a dedicated 14-day log group.
    template.hasResourceProperties('AWS::Logs::LogGroup', { RetentionInDays: 14 });
  });
});

describe('GalaxyPythonFunction', () => {
  test('synths a Python 3.13 arm64 function with a 14-day log group and uv-bundled asset code', () => {
    const template = synthStack((stack) => {
      new GalaxyPythonFunction(stack, 'HealthFunction', {
        component: 'baseline',
        entry: FIXTURE_SERVICE,
        handler: 'fixture_pkg.handler.handler',
        environment: { BUILD_VERSION: '1.2.3' },
      });
    });

    template.hasResourceProperties('AWS::Lambda::Function', {
      Runtime: 'python3.13',
      Architectures: ['arm64'],
      MemorySize: 256,
      Timeout: 30,
      Handler: 'fixture_pkg.handler.handler',
      Environment: {
        Variables: {
          BUILD_VERSION: '1.2.3',
          // test-3: the construct sets the Powertools metrics namespace by
          // default so every Galaxy Lambda inherits it.
          POWERTOOLS_METRICS_NAMESPACE: 'Galaxy',
        },
      },
    });

    // Dedicated log group with 14-day retention, wired to the function.
    template.hasResourceProperties('AWS::Logs::LogGroup', { RetentionInDays: 14 });

    const functions = template.findResources('AWS::Lambda::Function');
    const fn = Object.values(functions)[0];
    // The dedicated log group is wired via LoggingConfig.LogGroup.
    expect(fn.Properties.LoggingConfig?.LogGroup).toBeDefined();
    // Local uv bundling produced an asset (synth would have thrown otherwise).
    expect(fn.Properties.Code.S3Key).toBeDefined();
    // Dev removal policy applied at the Resource level.
    expect(fn.DeletionPolicy).toBe('Delete');
  });
});