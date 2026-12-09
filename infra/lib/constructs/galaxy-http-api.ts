import { RemovalPolicy, Tags } from 'aws-cdk-lib';
import * as apigwv2 from 'aws-cdk-lib/aws-apigatewayv2';
import { HttpJwtAuthorizer } from 'aws-cdk-lib/aws-apigatewayv2-authorizers';
// AccessLogFormat lives in the REST API module and is reused for HTTP API
// stage access-log formatting (IAccessLogSettings.format is typed against it).
import { AccessLogFormat } from 'aws-cdk-lib/aws-apigateway';
import * as logs from 'aws-cdk-lib/aws-logs';
import { Construct } from 'constructs';

/**
 * Optional JWT authorizer seam for {@link GalaxyHttpApi}.
 *
 * The baseline health API is intentionally unauthenticated (recorded proposal
 * assumption); `add-identity-access` sets this property to attach a Cognito
 * JWT authorizer without restructuring any stack (HLD Decision 5).
 */
export interface GalaxyHttpAuthorizerConfig {
  /** Cognito user-pool issuer URL, e.g. `https://<domain>.auth.<region>.amazoncognito.com`. */
  readonly jwtIssuer: string;
  /** Intended JWT `aud` recipients; a token must match at least one. */
  readonly jwtAudience: string[];
}

export interface GalaxyHttpApiProps {
  /** Component-group tag value applied to this construct for clarity. */
  readonly component: string;
  /** Name of the HTTP API. */
  readonly apiName: string;
  readonly description?: string;
  /**
   * Optional authorizer seam. When set, a JWT authorizer becomes the API's
   * default authorizer; when omitted the API is unauthenticated.
   */
  readonly authorizer?: GalaxyHttpAuthorizerConfig;
  /** CORS preflight options; omitted means no CORS. */
  readonly corsPreflight?: apigwv2.CorsPreflightOptions;
  /**
   * Stage throttle. Defaults to `rateLimit: 100`, `burstLimit: 50`.
   */
  readonly throttle?: { readonly rateLimit: number; readonly burstLimit: number };
  /**
   * Per-route throttling (add-integration-hub F-07, design › §8.5): a map of
   * API Gateway route key (e.g. `"POST /invoke"`) to its rate/burst limits,
   * applied via the stage's `RouteSettings`. The L2 `HttpStage`/`addRoutes`
   * APIs in aws-cdk-lib 2.278 do not expose per-route settings, so when this
   * is set the construct builds the `$default` stage as an L1 `CfnStage`
   * (which carries `RouteSettings`); when omitted the stage is the L2
   * `HttpStage` exactly as before (no behaviour change for existing stacks).
   *
   * **Owning stacks MUST order the stage after the routes** when this is set:
   * `CreateStage` validates the `RouteSettings` route keys against the API's
   * routes at creation time, and CFN creates the stage and the routes in
   * parallel — without an explicit `stage.node.addDependency(<CfnRoute>)` for
   * every route the first deploy races and fails with "Unable to find Route
   * by key …" (observed on the first IntegrationHub deploy, 2026-12-08; the
   * hub stack does this right after its `addRoutes` calls).
   */
  readonly routeThrottles?: Record<
    string,
    { readonly rateLimit: number; readonly burstLimit: number }
  >;
}

/**
 * Shared API Gateway HTTP API construct (galaxy-aws-deploy skill).
 *
 * - `createDefaultStage: false` plus an explicit {@link apigwv2.HttpStage} so
 *   access logs and throttling are always configured (never the unlogged
 *   default stage).
 * - JSON access logs to a dedicated CloudWatch Logs log group with 14-day
 *   retention (`AwsSolutions-APIG1` remediated, not suppressed).
 * - Optional JWT authorizer seam for `add-identity-access`.
 * - Optional per-route throttling (`routeThrottles`, add-integration-hub
 *   F-07): when set, the stage is an L1 `CfnStage` carrying `RouteSettings`
 *   (the L2 `HttpStage` does not expose them); when omitted, the stage is the
 *   L2 `HttpStage` as before.
 *
 * Owning stacks add routes via `api.addRoutes(...)`.
 */
export class GalaxyHttpApi extends Construct {
  /** The HTTP API; add routes with `api.addRoutes(...)`. */
  public readonly api: apigwv2.HttpApi;
  /**
   * The explicit `$default` stage with access logs and throttling: an L2
   * `HttpStage` when no `routeThrottles` is configured, an L1 `CfnStage`
   * (carrying `RouteSettings`) when it is.
   */
  public readonly stage: apigwv2.HttpStage | apigwv2.CfnStage;

  constructor(scope: Construct, id: string, props: GalaxyHttpApiProps) {
    super(scope, id);

    Tags.of(this).add('component', props.component);

    const defaultAuthorizer = props.authorizer
      ? new HttpJwtAuthorizer('JwtAuthorizer', props.authorizer.jwtIssuer, {
          jwtAudience: props.authorizer.jwtAudience,
        })
      : undefined;

    this.api = new apigwv2.HttpApi(this, 'Api', {
      apiName: props.apiName,
      description: props.description,
      createDefaultStage: false,
      defaultAuthorizer,
      corsPreflight: props.corsPreflight,
    });

    const accessLogGroup = new logs.LogGroup(this, 'AccessLogs', {
      retention: logs.RetentionDays.TWO_WEEKS,
      removalPolicy: RemovalPolicy.DESTROY,
    });

    const throttle: apigwv2.ThrottleSettings = props.throttle ?? {
      rateLimit: 100,
      burstLimit: 50,
    };

    const routeThrottles = props.routeThrottles;
    if (routeThrottles && Object.keys(routeThrottles).length > 0) {
      // Per-route throttling (add-integration-hub F-07, design › §8.5). The L2
      // HttpStage does not expose RouteSettings, so the $default stage is built
      // as an L1 CfnStage carrying both the stage default and the per-route
      // limits. Access logs + autoDeploy match the L2 path exactly.
      //
      // NOTE: the L1 `routeSettings` prop is typed `any | IResolvable` (no L1
      // property transform), so the per-route entries must carry CFN-native
      // PascalCase keys — unlike `defaultRouteSettings`, which is a typed
      // `RouteSettingsProperty` and is transformed automatically.
      const routeSettings: Record<string, Record<string, number>> = {};
      for (const [routeKey, limits] of Object.entries(routeThrottles)) {
        routeSettings[routeKey] = {
          ThrottlingBurstLimit: limits.burstLimit,
          ThrottlingRateLimit: limits.rateLimit,
        };
      }
      this.stage = new apigwv2.CfnStage(this, 'Stage', {
        apiId: this.api.apiId,
        stageName: '$default',
        autoDeploy: true,
        accessLogSettings: {
          destinationArn: accessLogGroup.logGroupArn,
          format: AccessLogFormat.jsonWithStandardFields().toString(),
        },
        defaultRouteSettings: {
          throttlingBurstLimit: throttle.burstLimit,
          throttlingRateLimit: throttle.rateLimit,
        },
        routeSettings,
      });
    } else {
      this.stage = new apigwv2.HttpStage(this, 'Stage', {
        httpApi: this.api,
        stageName: '$default',
        autoDeploy: true,
        accessLogSettings: {
          destination: new apigwv2.LogGroupLogDestination(accessLogGroup),
          format: AccessLogFormat.jsonWithStandardFields(),
        },
        throttle,
      });
    }
  }
}