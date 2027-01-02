import * as fs from 'node:fs';
import * as path from 'node:path';
import * as cdk from 'aws-cdk-lib';
import * as cloudfront from 'aws-cdk-lib/aws-cloudfront';
import * as origins from 'aws-cdk-lib/aws-cloudfront-origins';
import * as iam from 'aws-cdk-lib/aws-iam';
import * as s3 from 'aws-cdk-lib/aws-s3';
import * as s3deploy from 'aws-cdk-lib/aws-s3-deployment';
import * as cr from 'aws-cdk-lib/custom-resources';
import { Duration, Fn, RemovalPolicy, Tags, Validations } from 'aws-cdk-lib';
import { Construct } from 'constructs';
import { GalaxyPythonFunction } from './constructs/galaxy-python-function';
import { bundledContentHash } from './cr-trigger';
import { USER_POOL_DOMAIN } from './identity-stack';

const WEB_ACL_NAME = 'galaxy-dev-web';

/** The AppSync Events realtime address shape: `wss://<host>/event/realtime` (ADV-4). */
const LIVE_CHANNEL_URL_PATTERN = /^wss:\/\/[^/]+\/event\/realtime$/;

/** API path prefixes, each served by the component API that owns it. */
export interface WebHostingApis {
  readonly projectManagement: string;
  readonly identityAccess: string;
  readonly productOrdering: string;
  readonly orchestration: string;
  readonly productCatalog: string;
  readonly serviceCatalog: string;
  readonly eventHub: string;
  readonly modelRegistry: string;
}

const PREFIX: Record<keyof WebHostingApis, string> = {
  projectManagement: '/tmf-api/projectManagement/*',
  identityAccess: '/tmf-api/identityAccessManagement/*',
  productOrdering: '/tmf-api/productOrderingManagement/*',
  orchestration: '/tmf-api/processFlowManagement/*',
  productCatalog: '/tmf-api/productCatalogManagement/*',
  serviceCatalog: '/tmf-api/serviceCatalogManagement/*',
  eventHub: '/tmf-api/event/*',
  modelRegistry: '/tmf-api/modelRegistryManagement/*',
};

export interface WebHostingStackProps extends cdk.StackProps {
  /**
   * Endpoints (`https://…`) of the APIs the two apps call. The event hub
   * endpoint arrives as `eventHubApiEndpoint`, so it is not repeated here.
   */
  readonly apis: Omit<WebHostingApis, 'eventHub'>;
  readonly webClientClientId: string;
  /** Bucket the portal uploads documents to with presigned requests. */
  readonly documentsBucketName: string;
  /** Built app folders (`npm run build`). */
  readonly studioDist: string;
  readonly portalDist: string;
  /**
   * Event hub HTTP API endpoint (`eventHub.apiEndpoint`). Studio forwards
   * `/tmf-api/event/*` to it on its own origin; the Portal does not.
   */
  readonly eventHubApiEndpoint: string;
  /**
   * AppSync Events realtime endpoint (`wss://<host>/event/realtime`, the
   * `eventsRealtimeEndpoint` public identifier). When present the Portal's
   * runtime config carries `VITE_APPSYNC_EVENTS_URL` and its CSP `connect-src`
   * allows exactly `wss://<host>`; when absent the delivered banner and the
   * ≤ 30 s fallback stand.
   */
  readonly portalLiveChannelUrl?: string;
}

/**
 * Hosting for Galaxy Studio and the Project Portal (add-web-hosting, ADR-0048).
 *
 * Each app has a private bucket and a CloudFront distribution. The distribution
 * also forwards the API paths the app calls, so the browser only talks to one
 * origin and no API needs CORS. One web ACL protects both.
 */
export class WebHostingStack extends cdk.Stack {
  constructor(scope: Construct, id: string, props: WebHostingStackProps) {
    super(scope, id, props);
    Tags.of(this).add('component', 'web-hosting');

    const webAclArn = this.webAcl();
    const signIn = `https://${USER_POOL_DOMAIN}.auth.${this.region}.amazoncognito.com`;
    const documents = `https://${props.documentsBucketName}.s3.${this.region}.amazonaws.com`;
    const liveChannelUrl = props.portalLiveChannelUrl;
    if (liveChannelUrl !== undefined && !LIVE_CHANNEL_URL_PATTERN.test(liveChannelUrl)) {
      // ADV-4: the host is derived by splitting the address, so its shape is checked at synth.
      throw new Error(
        'WebHostingStack: portalLiveChannelUrl must be the AppSync Events realtime address of the shape wss://<host>/event/realtime.',
      );
    }

    // The apps read this before they start. It holds public identifiers only.
    // "/" means the API paths are on the app's own origin.
    const baseConfig = {
      VITE_COGNITO_DOMAIN: signIn,
      VITE_COGNITO_CLIENT_ID: props.webClientClientId,
      VITE_PRODUCT_ORDERING_API_BASE_URL: '/',
    };
    const runtimeConfig = (config: Record<string, string>) =>
      `window.__GALAXY_CONFIG__ = ${this.toJsonString(config)};\n`;

    const studio = new WebApp(this, 'Studio', {
      dist: props.studioDist,
      // Studio reaches identity-access, the event hub and the model registry same-origin through its own
      // distribution (ADR-0048).
      runtimeConfig: runtimeConfig({
        ...baseConfig,
        VITE_IDENTITY_ACCESS_API_BASE_URL: '/',
        VITE_EVENT_HUB_API_BASE_URL: '/',
        VITE_MODEL_REGISTRY_API_BASE_URL: '/',
      }),
      webAclArn,
      connect: [signIn],
      apis: pick(
        { ...props.apis, eventHub: props.eventHubApiEndpoint },
        [
          'identityAccess',
          'orchestration',
          'productOrdering',
          'productCatalog',
          'serviceCatalog',
          'eventHub',
          'modelRegistry',
        ],
      ),
    });
    // No CORS: the Portal talks to the event hub only through its own live socket.
    const portalConnect = [signIn, documents];
    if (liveChannelUrl !== undefined) portalConnect.push(`wss://${Fn.select(2, Fn.split('/', liveChannelUrl))}`);
    const portal = new WebApp(this, 'Portal', {
      dist: props.portalDist,
      runtimeConfig: runtimeConfig({
        ...baseConfig,
        ...(liveChannelUrl !== undefined ? { VITE_APPSYNC_EVENTS_URL: liveChannelUrl } : {}),
      }),
      webAclArn,
      connect: portalConnect,
      apis: pick(
        { ...props.apis, eventHub: props.eventHubApiEndpoint },
        ['projectManagement', 'identityAccess', 'productOrdering'],
      ),
    });

    new cdk.CfnOutput(this, 'StudioUrl', { value: studio.url, description: 'Galaxy Studio' });
    new cdk.CfnOutput(this, 'PortalUrl', { value: portal.url, description: 'Project Portal' });
    new cdk.CfnOutput(this, 'WebAclArn', { value: webAclArn, description: 'Web ACL of both apps (us-east-1)' });

    // The one shared Lambda that copies the built files is a CDK internal.
    const copyReason = 'CDK BucketDeployment internal (aws-cdk-lib): its Lambda runtime, managed policy and copy permissions are set by aws-cdk-lib.';
    for (const node of this.node.children.filter((c) => c.node.id.startsWith('Custom::CDKBucketDeployment')))
      for (const rule of ['AwsSolutions-L1', 'AwsSolutions-IAM4', 'AwsSolutions-IAM5'])
        Validations.of(node).acknowledge({ id: rule, reason: copyReason });
  }

  /** The web ACL lives in us-east-1, so a function here manages it (see its handler). */
  private webAcl(): string {
    const acl = `arn:${this.partition}:wafv2:us-east-1:${this.account}:global/webacl/${WEB_ACL_NAME}/*`;
    const managedRules = `arn:${this.partition}:wafv2:us-east-1:${this.account}:global/managedruleset/*/*`;
    const fn = new GalaxyPythonFunction(this, 'WebFirewallFunction', {
      component: 'web-hosting',
      entry: path.join(__dirname, '..', 'lambda', 'web-firewall'),
      handler: 'galaxy_web_firewall.handler.lambda_handler',
      description: 'Galaxy web-hosting CloudFront web ACL custom resource (add-web-hosting)',
      timeout: Duration.minutes(5),
      policyStatements: [
        // Listing has no resource-level permission.
        new iam.PolicyStatement({ actions: ['wafv2:ListWebACLs'], resources: ['*'] }),
        new iam.PolicyStatement({
          actions: ['wafv2:CreateWebACL', 'wafv2:UpdateWebACL'],
          resources: [acl, managedRules],
        }),
        new iam.PolicyStatement({ actions: ['wafv2:DeleteWebACL', 'wafv2:TagResource'], resources: [acl] }),
      ],
    });
    const provider = new cr.Provider(this, 'WebFirewallProvider', { onEventHandler: fn });
    const resource = new cdk.CustomResource(this, 'WebFirewall', {
      serviceToken: provider.serviceToken,
      resourceType: 'Custom::GalaxyWebFirewall',
      properties: {
        Name: WEB_ACL_NAME,
        Tags: { project: 'galaxy', env: 'dev', component: 'web-hosting' },
        contentHash: bundledContentHash(fn.entry),
      },
    });

    Validations.of(fn).acknowledge({
      id: 'AwsSolutions-L1',
      reason: 'Galaxy standardizes on Python 3.13 (AGENTS.md section 5).',
    });
    if (fn.role) {
      Validations.of(fn.role).acknowledge({
        id: 'AwsSolutions-IAM4',
        reason: 'AWSLambdaBasicExecutionRole (CloudWatch Logs write only), the standard minimal Lambda role.',
      });
      Validations.of(fn.role).acknowledge({
        id: 'AwsSolutions-IAM5',
        reason: 'ListWebACLs has no resource-level permission. Writes are limited to the one named web ACL (WAF appends a generated id) and the AWS managed rule sets it uses.',
      });
    }
    for (const rule of ['AwsSolutions-L1', 'AwsSolutions-IAM4', 'AwsSolutions-IAM5'])
      Validations.of(provider).acknowledge({
        id: rule,
        reason: 'CDK custom-resources Provider framework internal (aws-cdk-lib), not set by Galaxy.',
      });
    return resource.getAttString('Arn');
  }
}

function pick(apis: WebHostingApis, names: (keyof WebHostingApis)[]): Record<string, string> {
  return Object.fromEntries(names.map((n) => [PREFIX[n], apis[n]]));
}

interface WebAppProps {
  readonly dist: string;
  readonly runtimeConfig: string;
  readonly webAclArn: string;
  /** Other origins the page may call. */
  readonly connect: string[];
  /** CloudFront path pattern to API endpoint. */
  readonly apis: Record<string, string>;
}

class WebApp extends Construct {
  readonly url: string;

  constructor(scope: Construct, id: string, props: WebAppProps) {
    super(scope, id);

    const bucket = new s3.Bucket(this, 'Files', {
      encryption: s3.BucketEncryption.S3_MANAGED,
      blockPublicAccess: s3.BlockPublicAccess.BLOCK_ALL,
      enforceSSL: true,
      // Built files only. Every release writes them again.
      removalPolicy: RemovalPolicy.DESTROY,
    });

    const headers = new cloudfront.ResponseHeadersPolicy(this, 'Headers', {
      securityHeadersBehavior: {
        contentSecurityPolicy: {
          override: true,
          contentSecurityPolicy: [
            "default-src 'none'",
            "script-src 'self'",
            // The plan graph and the component library position elements with inline styles.
            "style-src 'self' 'unsafe-inline'",
            "img-src 'self' data: blob:",
            "font-src 'self' data:",
            `connect-src 'self' ${props.connect.join(' ')}`,
            "base-uri 'none'",
            "form-action 'self'",
            "frame-ancestors 'none'",
          ].join('; '),
        },
        contentTypeOptions: { override: true },
        frameOptions: { frameOption: cloudfront.HeadersFrameOption.DENY, override: true },
        referrerPolicy: { referrerPolicy: cloudfront.HeadersReferrerPolicy.NO_REFERRER, override: true },
        strictTransportSecurity: { accessControlMaxAge: Duration.days(365), override: true },
      },
    });

    // The app routes in the browser: every address that is not a file is the app.
    // A distribution-wide error page would also replace the APIs' own errors.
    const routes = new cloudfront.Function(this, 'Routes', {
      runtime: cloudfront.FunctionRuntime.JS_2_0,
      code: cloudfront.FunctionCode.fromInline(
        "function handler(event) { var r = event.request;" +
          " if (!r.uri.startsWith('/assets/') && r.uri !== '/runtime-config.js') r.uri = '/index.html';" +
          ' return r; }',
      ),
    });

    const additionalBehaviors: Record<string, cloudfront.BehaviorOptions> = {};
    for (const [pattern, endpoint] of Object.entries(props.apis))
      additionalBehaviors[pattern] = {
        origin: new origins.HttpOrigin(Fn.select(2, Fn.split('/', endpoint))),
        allowedMethods: cloudfront.AllowedMethods.ALLOW_ALL,
        cachePolicy: cloudfront.CachePolicy.CACHING_DISABLED,
        // Forwards Authorization. API Gateway needs its own Host header.
        originRequestPolicy: cloudfront.OriginRequestPolicy.ALL_VIEWER_EXCEPT_HOST_HEADER,
        viewerProtocolPolicy: cloudfront.ViewerProtocolPolicy.HTTPS_ONLY,
      };

    const distribution = new cloudfront.Distribution(this, 'Distribution', {
      comment: `Galaxy ${id} (dev)`,
      defaultBehavior: {
        origin: origins.S3BucketOrigin.withOriginAccessControl(bucket),
        viewerProtocolPolicy: cloudfront.ViewerProtocolPolicy.REDIRECT_TO_HTTPS,
        cachePolicy: cloudfront.CachePolicy.CACHING_OPTIMIZED,
        responseHeadersPolicy: headers,
        functionAssociations: [{ function: routes, eventType: cloudfront.FunctionEventType.VIEWER_REQUEST }],
      },
      additionalBehaviors,
      webAclId: props.webAclArn,
      priceClass: cloudfront.PriceClass.PRICE_CLASS_100,
      httpVersion: cloudfront.HttpVersion.HTTP2_AND_3,
    });
    this.url = `https://${distribution.distributionDomainName}`;

    // Asset names carry a content hash, so they never change. Old ones stay:
    // a tab opened before a release may still ask for them.
    const files = s3deploy.Source.asset(props.dist);
    const assets = new s3deploy.BucketDeployment(this, 'Assets', {
      sources: [files],
      destinationBucket: bucket,
      exclude: ['*'],
      include: ['assets/*'],
      prune: false,
      cacheControl: [s3deploy.CacheControl.fromString('public, max-age=31536000, immutable')],
    });
    const pages = new s3deploy.BucketDeployment(this, 'Pages', {
      sources: [files, s3deploy.Source.data('runtime-config.js', props.runtimeConfig)],
      destinationBucket: bucket,
      exclude: ['assets/*'],
      prune: false,
      cacheControl: [s3deploy.CacheControl.fromString('no-cache')],
      distribution,
      distributionPaths: ['/index.html', '/runtime-config.js'],
    });
    // The new page must not appear before the files it loads.
    pages.node.addDependency(assets);

    Validations.of(bucket).acknowledge({
      id: 'AwsSolutions-S1',
      reason: 'Holds public app files that only CloudFront reads. Server access logs would add cost and no evidence.',
    });
    Validations.of(distribution).acknowledge({
      id: 'AwsSolutions-CFR1',
      reason: 'The showcase is shown from any country. Every API call needs a signed-in user.',
    });
    Validations.of(distribution).acknowledge({
      id: 'AwsSolutions-CFR3',
      reason: 'WAF metrics and sampled requests plus the API access logs cover the showcase. Standard logs would add storage cost.',
    });
    Validations.of(distribution).acknowledge({
      id: 'AwsSolutions-CFR4',
      reason: 'The default cloudfront.net certificate fixes the viewer TLS policy. Origins use TLS 1.2. A custom domain would allow a stricter policy.',
    });
  }
}

/**
 * A built app folder. Tests and `cdk synth` also run without a build, so a page
 * that says so takes its place. `scripts/release.mjs` always builds first.
 */
export function builtApp(name: string): string {
  const dist = path.join(__dirname, '..', '..', 'apps', name, 'dist');
  if (fs.existsSync(path.join(dist, 'index.html'))) return dist;
  console.warn(`apps/${name} is not built. Using a placeholder page. Run: npm run build -w @galaxy/${name}`);
  return path.join(__dirname, '..', 'assets', 'app-not-built');
}
