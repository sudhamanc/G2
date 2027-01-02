import * as fs from 'node:fs';
import * as os from 'node:os';
import * as path from 'node:path';
import * as cdk from 'aws-cdk-lib';
import { Match, Template } from 'aws-cdk-lib/assertions';
import { CachePolicy, OriginRequestPolicy } from 'aws-cdk-lib/aws-cloudfront';
import { USER_POOL_DOMAIN } from '../lib/identity-stack';
import { ProjectManagementStack } from '../lib/project-management-stack';
import { WebHostingStack, builtApp } from '../lib/web-hosting-stack';
import { PORTAL_ORIGIN, STUDIO_ORIGIN } from '../lib/web-origins';

/** Hosting of the two web apps (add-web-hosting, ADR-0048, TM-1). */

const ACCOUNT = '123456789012';
const REGION = 'us-east-2';
const WEB_CLIENT_ID = 'web-client-id';
const DOCUMENTS_BUCKET = 'documents-bucket';
const api = (name: string) => `https://${name}.execute-api.${REGION}.amazonaws.com`;
const placeholder = path.join(__dirname, '..', 'assets', 'app-not-built');
const SIGN_IN = `https://${USER_POOL_DOMAIN}.auth.${REGION}.amazoncognito.com`;
const DOCUMENTS_HOST = `https://${DOCUMENTS_BUCKET}.s3.${REGION}.amazonaws.com`;
const EVENT_HUB_API = api('event-hub');
const EVENT_HUB_HOST = 'event-hub.execute-api.us-east-2.amazonaws.com';
const PORTAL_LIVE_CHANNEL_URL = 'wss://abc123.appsync-realtime-api.us-east-2.amazonaws.com/event/realtime';
const PORTAL_LIVE_CHANNEL_HOST = 'abc123.appsync-realtime-api.us-east-2.amazonaws.com';
const APPS = ['Studio', 'Portal'] as const;

const buildTemplate = (portalLiveChannelUrl?: string): Template => {
  const app = new cdk.App({ outdir: fs.mkdtempSync(path.join(os.tmpdir(), 'galaxy-web-hosting-test-')) });
  const stack = new WebHostingStack(app, 'Galaxy-dev-WebHosting', {
    env: { account: ACCOUNT, region: REGION },
    apis: {
      projectManagement: api('pm'),
      identityAccess: api('identity'),
      productOrdering: api('ordering'),
      orchestration: api('orchestration'),
      productCatalog: api('products'),
      serviceCatalog: api('services'),
      modelRegistry: api('model-registry'),
    },
    eventHubApiEndpoint: EVENT_HUB_API,
    ...(portalLiveChannelUrl !== undefined ? { portalLiveChannelUrl } : {}),
    webClientClientId: WEB_CLIENT_ID,
    documentsBucketName: DOCUMENTS_BUCKET,
    studioDist: placeholder,
    portalDist: placeholder,
  });
  return Template.fromStack(stack);
};

const template = buildTemplate();
/** The same hosting, with the Portal's live channel address configured. */
const liveTemplate = buildTemplate(PORTAL_LIVE_CHANNEL_URL);

type CacheBehavior = {
  PathPattern?: string;
  TargetOriginId: string;
  CachePolicyId?: string;
  OriginRequestPolicyId?: string;
  ResponseHeadersPolicyId?: unknown;
  ViewerProtocolPolicy?: string;
  AllowedMethods?: string[];
  FunctionAssociations?: { EventType: string; FunctionARN: unknown }[];
};
type Origin = {
  Id: string;
  DomainName: unknown;
  OriginAccessControlId?: unknown;
  CustomOriginConfig?: { OriginProtocolPolicy: string; OriginSSLProtocols: string[] };
  S3OriginConfig?: unknown;
};
type DistributionConfig = {
  Comment: string;
  DefaultCacheBehavior: CacheBehavior;
  CacheBehaviors: CacheBehavior[];
  Origins: Origin[];
  CustomErrorResponses?: unknown;
  WebACLId: unknown;
};
type Distribution = {
  Properties: {
    DistributionConfig: DistributionConfig;
  };
};
const distribution = (comment: string, tpl: Template = template) =>
  (Object.values(tpl.findResources('AWS::CloudFront::Distribution')) as Distribution[])
    .find((d) => d.Properties.DistributionConfig.Comment.includes(comment))!.Properties.DistributionConfig;

type SecurityHeaders = {
  ContentSecurityPolicy: { ContentSecurityPolicy: string; Override: boolean };
  ContentTypeOptions: { Override: boolean };
  FrameOptions: { FrameOption: string; Override: boolean };
  ReferrerPolicy: { ReferrerPolicy: string; Override: boolean };
  StrictTransportSecurity: { AccessControlMaxAgeSec: number; Override: boolean };
};
type ResponseHeadersPolicy = {
  Properties: {
    ResponseHeadersPolicyConfig: { SecurityHeadersConfig: SecurityHeaders };
  };
};
/** The response-headers policy each distribution attaches to its default behavior. */
const securityHeaders = (app: string, tpl: Template = template): SecurityHeaders => {
  const ref = distribution(app, tpl).DefaultCacheBehavior.ResponseHeadersPolicyId as { Ref: string };
  const policies = tpl.findResources('AWS::CloudFront::ResponseHeadersPolicy') as Record<string, ResponseHeadersPolicy>;
  const policy = policies[ref.Ref];
  expect(policy).toBeDefined();
  return policy.Properties.ResponseHeadersPolicyConfig.SecurityHeadersConfig;
};
/** The CSP directives of an app as `directive -> space-separated sources`. */
const cspDirectives = (app: string, tpl: Template = template): Record<string, string> => {
  const csp = securityHeaders(app, tpl).ContentSecurityPolicy.ContentSecurityPolicy;
  return Object.fromEntries(
    csp.split('; ').map((directive) => {
      const [name, ...sources] = directive.trim().split(/\s+/);
      return [name, sources.join(' ')];
    }),
  );
};

type BucketDeployment = {
  Properties: {
    SourceMarkers?: Record<string, string>[];
    SystemMetadata?: Record<string, string>;
    DistributionPaths?: string[];
    Exclude?: string[];
    Include?: string[];
  };
};
const deployment = (app: string, kind: 'Assets' | 'Pages', tpl: Template = template): BucketDeployment['Properties'] => {
  const all = tpl.findResources('Custom::CDKBucketDeployment') as Record<string, BucketDeployment>;
  const entry = Object.entries(all).find(([id]) => id.startsWith(`${app}${kind}`));
  expect(entry).toBeDefined();
  return entry![1].Properties;
};
/** The `/runtime-config.js` object the stack writes into an app's bucket. */
const runtimeConfig = (app: string, tpl: Template = template): Record<string, string> => {
  const markers = deployment(app, 'Pages', tpl).SourceMarkers ?? [];
  const raw = markers.flatMap((marker) => Object.values(marker)).find((value) => value.startsWith('{'));
  expect(raw).toBeDefined();
  return JSON.parse(raw!) as Record<string, string>;
};

let projectManagementTemplate: Template | undefined;
/** The project-management stack, synthesized once (the documents bucket lives there). */
const projectManagement = (): Template => {
  if (projectManagementTemplate) return projectManagementTemplate;
  const app = new cdk.App({ outdir: fs.mkdtempSync(path.join(os.tmpdir(), 'galaxy-web-hosting-pm-test-')) });
  cdk.Tags.of(app).add('project', 'galaxy');
  cdk.Tags.of(app).add('env', 'dev');
  const stack = new ProjectManagementStack(app, 'Galaxy-dev-ProjectManagement', {
    env: { account: ACCOUNT, region: REGION },
    dsqlClusterEndpoint: 'cluster-endpoint.example',
    dsqlClusterArn: `arn:aws:dsql:${REGION}:${ACCOUNT}:cluster/abc123`,
    idempotencyTableName: 'galaxy-idempotency',
    dedupeTableName: 'galaxy-event-dedupe',
    policyStoreId: 'policy-store-id-1234',
    policyStoreArn: `arn:aws:verifiedpermissions:${REGION}:${ACCOUNT}:policy-store/policy-store-id-1234`,
    userPoolId: 'user-pool-id-1234',
    webClientClientId: 'web-client-id-1234',
    hubPublishUrl: 'https://hub-api.example.com/tmf-api/event/v4/publish',
    hubApiUrl: 'https://hub-api.example.com',
    productOrderingApiUrl: 'https://product-ordering-api.example.com',
    authTokenEndpoint: `https://${USER_POOL_DOMAIN}.auth.${REGION}.amazoncognito.com/oauth2/token`,
    partyAccountApiUrl: 'https://party-account-api.example.com',
    m2mClientId: 'project-management-m2m-id-9012',
    notificationsM2mClientId: 'notifications-m2m-id-4321',
    productOrderingM2mClientId: 'product-ordering-m2m-id-5678',
  });
  projectManagementTemplate = Template.fromStack(stack);
  return projectManagementTemplate;
};

test('each app forwards only the API paths it calls', () => {
  const paths = (app: string) => distribution(app).CacheBehaviors.map((b) => b.PathPattern!).sort();
  expect(paths('Studio')).toEqual([
    '/tmf-api/event/*',
    '/tmf-api/identityAccessManagement/*',
    '/tmf-api/modelRegistryManagement/*',
    '/tmf-api/processFlowManagement/*',
    '/tmf-api/productCatalogManagement/*',
    '/tmf-api/productOrderingManagement/*',
    '/tmf-api/serviceCatalogManagement/*',
  ]);
  expect(paths('Portal')).toEqual([
    '/tmf-api/identityAccessManagement/*',
    '/tmf-api/productOrderingManagement/*',
    '/tmf-api/projectManagement/*',
  ]);
});

test('both distributions use the web ACL and leave API errors alone', () => {
  for (const app of APPS) {
    expect(distribution(app).WebACLId).toEqual({ 'Fn::GetAtt': [expect.stringMatching(/^WebFirewall/), 'Arn'] });
    expect(distribution(app).CustomErrorResponses).toBeUndefined();
  }
});

test('the files are private and only served over HTTPS', () => {
  template.resourceCountIs('AWS::S3::Bucket', 2);
  template.allResourcesProperties('AWS::S3::Bucket', {
    PublicAccessBlockConfiguration: {
      BlockPublicAcls: true, BlockPublicPolicy: true, IgnorePublicAcls: true, RestrictPublicBuckets: true,
    },
  });
});

test('the content policy allows no foreign script, and only the portal reaches the documents bucket', () => {
  const policies = JSON.stringify(template.findResources('AWS::CloudFront::ResponseHeadersPolicy'));
  expect(policies.match(/script-src 'self';/g)).toHaveLength(2);
  expect(policies.match(/https:\/\/documents-bucket\.s3\.us-east-2\.amazonaws\.com/g)).toHaveLength(1);
  expect(policies).not.toMatch(/\*\.amazonaws\.com/);
});

test('the firewall function can only change the one web ACL', () => {
  template.hasResourceProperties('AWS::IAM::Policy', {
    PolicyDocument: {
      Statement: Match.arrayWith([
        Match.objectLike({
          Action: ['wafv2:DeleteWebACL', 'wafv2:TagResource'],
          Resource: { 'Fn::Join': ['', Match.arrayWith([':wafv2:us-east-1:123456789012:global/webacl/galaxy-dev-web/*'])] },
        }),
      ]),
    },
  });
});

test('the firewall function may create and update only the named ACL and its managed rule sets', () => {
  const policies = template.findResources('AWS::IAM::Policy') as Record<
    string,
    { Properties: { PolicyDocument: { Statement: { Action: string | string[]; Resource: unknown }[] } } }
  >;
  const statements = Object.values(policies).flatMap((p) => p.Properties.PolicyDocument.Statement);
  const actionsFor = (action: string) =>
    statements
      .filter((s) => (Array.isArray(s.Action) ? s.Action : [s.Action]).includes(action))
      .map((s) => JSON.stringify(s.Resource));
  // The template joins the ARN from "arn:", the partition and the name suffix.
  const namedAcl = `:wafv2:us-east-1:${ACCOUNT}:global/webacl/galaxy-dev-web/*`;
  const managedRules = `:wafv2:us-east-1:${ACCOUNT}:global/managedruleset/*/*`;

  expect(actionsFor('wafv2:ListWebACLs')).toEqual(['"*"']);
  for (const action of ['wafv2:CreateWebACL', 'wafv2:UpdateWebACL']) {
    expect(actionsFor(action)).toHaveLength(1);
    expect(actionsFor(action)[0]).toContain(namedAcl);
    expect(actionsFor(action)[0]).toContain(managedRules);
  }
  for (const action of ['wafv2:DeleteWebACL', 'wafv2:TagResource']) {
    expect(actionsFor(action)).toHaveLength(1);
    expect(actionsFor(action)[0]).toContain(namedAcl);
    expect(actionsFor(action)[0]).not.toContain('managedruleset');
    expect(actionsFor(action)[0]).not.toContain('"*"');
  }
});

test('an app address serves the app, and files keep their own address', () => {
  const [routes] = Object.values(template.findResources('AWS::CloudFront::Function')) as {
    Properties: { FunctionCode: string };
  }[];
  const route = new Function(`${routes.Properties.FunctionCode}; return handler;`)() as (e: {
    request: { uri: string };
  }) => { uri: string };
  const uri = (u: string) => route({ request: { uri: u } }).uri;
  expect(uri('/')).toBe('/index.html');
  expect(uri('/projects/site.a/status')).toBe('/index.html');
  expect(uri('/assets/index-abc.js')).toBe('/assets/index-abc.js');
  expect(uri('/runtime-config.js')).toBe('/runtime-config.js');
});

test('an app that has not been built gets the placeholder page', () => {
  const warn = jest.spyOn(console, 'warn').mockImplementation(() => undefined);
  expect(builtApp('no-such-app')).toBe(placeholder);
  expect(warn).toHaveBeenCalled();
});

test('sign-in accepts exactly the hosted app addresses', () => {
  const lib = fs.readFileSync(path.join(__dirname, '..', 'lib', 'identity-stack.ts'), 'utf8');
  expect(lib).toContain('webOrigins(STUDIO_ORIGIN, PORTAL_ORIGIN).map((o) => `${o}/`)');
  for (const origin of [STUDIO_ORIGIN, PORTAL_ORIGIN]) expect(origin).toMatch(/^https:\/\/[a-z0-9]+\.cloudfront\.net$/);
});

// ---------------------------------------------------------------------------
// Spec scenario coverage (openspec/changes/add-web-hosting/specs/*/spec.md)
// ---------------------------------------------------------------------------

test.each(APPS)('a screen opens from its own address: %s serves the app bucket through OAC and rewrites deep links', (app) => {
  const config = distribution(app);
  const defaultOrigin = config.Origins.find((o) => o.Id === config.DefaultCacheBehavior.TargetOriginId)!;
  expect(defaultOrigin.S3OriginConfig).toBeDefined();
  expect(defaultOrigin.OriginAccessControlId).toBeDefined();
  expect(config.DefaultCacheBehavior.CachePolicyId).toBe(CachePolicy.CACHING_OPTIMIZED.cachePolicyId);
  expect(config.DefaultCacheBehavior.ResponseHeadersPolicyId).toBeDefined();
  const associations = config.DefaultCacheBehavior.FunctionAssociations ?? [];
  expect(associations).toHaveLength(1);
  expect(associations[0]).toMatchObject({ EventType: 'viewer-request' });
  // Only the app's own path is rewritten; API paths pass through untouched.
  for (const behavior of config.CacheBehaviors) expect(behavior.FunctionAssociations ?? []).toHaveLength(0);
});

test.each(APPS)('unencrypted requests to %s are redirected to the encrypted address', (app) => {
  expect(distribution(app).DefaultCacheBehavior.ViewerProtocolPolicy).toBe('redirect-to-https');
});

test.each(APPS)('data still needs a sign-in: %s API paths are uncached, keep their methods and forward the caller\'s headers', (app) => {
  const config = distribution(app);
  expect(config.CacheBehaviors.length).toBeGreaterThan(0);
  for (const behavior of config.CacheBehaviors) {
    expect(behavior.CachePolicyId).toBe(CachePolicy.CACHING_DISABLED.cachePolicyId);
    expect(behavior.OriginRequestPolicyId).toBe(OriginRequestPolicy.ALL_VIEWER_EXCEPT_HOST_HEADER.originRequestPolicyId);
    expect(behavior.ViewerProtocolPolicy).toBe('https-only');
    expect(behavior.AllowedMethods).toEqual(expect.arrayContaining(['GET', 'HEAD', 'OPTIONS', 'PUT', 'PATCH', 'POST', 'DELETE']));
    const origin = config.Origins.find((o) => o.Id === behavior.TargetOriginId)!;
    expect(origin.CustomOriginConfig).toEqual({ OriginProtocolPolicy: 'https-only', OriginSSLProtocols: ['TLSv1.2'] });
  }
});

test.each(APPS)('another site cannot embed %s: framing is denied and scripts come only from the app itself', (app) => {
  const headers = securityHeaders(app);
  const csp = cspDirectives(app);
  expect(csp['default-src']).toBe("'none'");
  expect(csp['script-src']).toBe("'self'");
  expect(csp['frame-ancestors']).toBe("'none'");
  expect(csp['base-uri']).toBe("'none'");
  expect(csp['form-action']).toBe("'self'");
  expect(headers.ContentSecurityPolicy.Override).toBe(true);
  expect(headers.FrameOptions).toEqual({ FrameOption: 'DENY', Override: true });
  expect(headers.ContentTypeOptions).toEqual({ Override: true });
  expect(headers.ReferrerPolicy).toEqual({ ReferrerPolicy: 'no-referrer', Override: true });
  expect(headers.StrictTransportSecurity).toEqual({ AccessControlMaxAgeSec: 31536000, Override: true });
});

test('upload is allowed from the portal: its connect-src names only its origin, sign-in and the exact documents host', () => {
  const portal = cspDirectives('Portal')['connect-src'].split(' ');
  expect(portal.filter((source) => source === DOCUMENTS_HOST)).toHaveLength(1);
  expect([...portal].sort()).toEqual(["'self'", SIGN_IN, DOCUMENTS_HOST].sort());
  expect(portal).not.toContain('*');

  const studio = cspDirectives('Studio')['connect-src'].split(' ');
  expect([...studio].sort()).toEqual(["'self'", SIGN_IN].sort());
  expect(studio).not.toContain(DOCUMENTS_HOST);

  // No wildcard or path-style S3 host anywhere in the policies (TM-1, TM-6).
  const policies = JSON.stringify(template.findResources('AWS::CloudFront::ResponseHeadersPolicy'));
  expect(policies).not.toMatch(/\*\.amazonaws\.com/);
  expect(policies).not.toContain(`https://s3.${REGION}.amazonaws.com`);
});

test('upload is refused from another site: the documents bucket accepts browser requests only from the portal origin', () => {
  const buckets = projectManagement().findResources('AWS::S3::Bucket') as Record<
    string,
    { Properties: { BucketName?: string; CorsConfiguration?: { CorsRules: Record<string, unknown>[] } } }
  >;
  const documentsBucket = Object.values(buckets).find((b) => b.Properties.BucketName === 'galaxy-dev-project-management-documents');
  expect(documentsBucket).toBeDefined();
  expect(documentsBucket!.Properties.CorsConfiguration?.CorsRules).toEqual([
    {
      AllowedHeaders: ['*'],
      AllowedMethods: ['GET', 'PUT'],
      AllowedOrigins: [PORTAL_ORIGIN],
      MaxAge: 3600,
    },
  ]);
}, 300_000);

const PUBLIC_RUNTIME_CONFIG: Record<(typeof APPS)[number], Record<string, string>> = {
  // Studio calls identity-access, the event hub and the model registry same-origin through the Studio distribution.
  Studio: {
    VITE_COGNITO_DOMAIN: SIGN_IN,
    VITE_COGNITO_CLIENT_ID: WEB_CLIENT_ID,
    VITE_PRODUCT_ORDERING_API_BASE_URL: '/',
    VITE_IDENTITY_ACCESS_API_BASE_URL: '/',
    VITE_EVENT_HUB_API_BASE_URL: '/',
    VITE_MODEL_REGISTRY_API_BASE_URL: '/',
  },
  Portal: {
    VITE_COGNITO_DOMAIN: SIGN_IN,
    VITE_COGNITO_CLIENT_ID: WEB_CLIENT_ID,
    VITE_PRODUCT_ORDERING_API_BASE_URL: '/',
  },
};

test.each(APPS)('sign-in returns to the app: %s runtime config carries only public settings and is refreshed on release', (app) => {
  expect(runtimeConfig(app)).toEqual(PUBLIC_RUNTIME_CONFIG[app]);
  // The file must hold no secret — only the public identifiers above.
  expect(JSON.stringify(runtimeConfig(app))).not.toMatch(/secret|password|api[_-]?key|token/i);
  const pages = deployment(app, 'Pages');
  expect(pages.SystemMetadata?.['cache-control']).toBe('no-cache');
  expect(pages.DistributionPaths).toEqual(['/index.html', '/runtime-config.js']);
});

test('the app files are private: only a signed CloudFront request from their own distribution can read them', () => {
  const buckets = template.findResources('AWS::S3::Bucket') as Record<
    string,
    { Properties: { PublicAccessBlockConfiguration: Record<string, boolean>; BucketEncryption?: unknown } }
  >;
  expect(Object.keys(buckets)).toHaveLength(2);
  for (const bucket of Object.values(buckets)) {
    expect(bucket.Properties.PublicAccessBlockConfiguration).toEqual({
      BlockPublicAcls: true,
      BlockPublicPolicy: true,
      IgnorePublicAcls: true,
      RestrictPublicBuckets: true,
    });
    expect(bucket.Properties.BucketEncryption).toBeDefined();
  }

  const oacs = template.findResources('AWS::CloudFront::OriginAccessControl') as Record<
    string,
    { Properties: { OriginAccessControlConfig: Record<string, string> } }
  >;
  expect(Object.keys(oacs)).toHaveLength(2);
  for (const oac of Object.values(oacs)) {
    expect(oac.Properties.OriginAccessControlConfig).toMatchObject({
      OriginAccessControlOriginType: 's3',
      SigningBehavior: 'always',
      SigningProtocol: 'sigv4',
    });
  }

  const policies = template.findResources('AWS::S3::BucketPolicy') as Record<
    string,
    {
      Properties: {
        PolicyDocument: {
          Statement: { Effect: string; Action: string; Principal: unknown; Condition?: Record<string, unknown> }[];
        };
      };
    }
  >;
  expect(Object.keys(policies)).toHaveLength(2);
  for (const policy of Object.values(policies)) {
    const statements = policy.Properties.PolicyDocument.Statement;
    expect(statements).toHaveLength(2);
    const deny = statements.find((s) => s.Effect === 'Deny')!;
    expect(deny.Action).toBe('s3:*');
    expect(deny.Principal).toEqual({ AWS: '*' });
    expect(deny.Condition).toEqual({ Bool: { 'aws:SecureTransport': 'false' } });

    const allow = statements.find((s) => s.Effect === 'Allow')!;
    expect(allow.Action).toBe('s3:GetObject');
    expect(allow.Principal).toEqual({ Service: 'cloudfront.amazonaws.com' });
    const sourceArn = JSON.stringify(allow.Condition);
    expect(sourceArn).toContain('AWS:SourceArn');
    expect(sourceArn).toContain(':cloudfront::');
    expect(sourceArn).toContain(':distribution/');
  }
});

// ---------------------------------------------------------------------------
// Hosting, live channel and hosted Studio forwarding
// (openspec/changes/assign-projects-through-user-groups, task 6.5, D11)
// ---------------------------------------------------------------------------

describe('hosting, live channel and hosted Studio forwarding', () => {
  test('the hosted Studio forwards the event hub interface on its own address, uncached and with the caller\'s token', () => {
    const config = distribution('Studio');
    const eventHub = config.CacheBehaviors.find((b) => b.PathPattern === '/tmf-api/event/*');
    expect(eventHub).toBeDefined();
    expect(eventHub!.CachePolicyId).toBe(CachePolicy.CACHING_DISABLED.cachePolicyId);
    expect(eventHub!.OriginRequestPolicyId).toBe(OriginRequestPolicy.ALL_VIEWER_EXCEPT_HOST_HEADER.originRequestPolicyId);
    expect(eventHub!.ViewerProtocolPolicy).toBe('https-only');
    expect(eventHub!.AllowedMethods).toEqual(
      expect.arrayContaining(['GET', 'HEAD', 'OPTIONS', 'PUT', 'PATCH', 'POST', 'DELETE']),
    );
    // A plain pass-through behavior: no app rewrite, no response policy, no CORS configuration.
    expect(eventHub!.FunctionAssociations ?? []).toHaveLength(0);
    expect(eventHub!.ResponseHeadersPolicyId).toBeUndefined();
    const origin = config.Origins.find((o) => o.Id === eventHub!.TargetOriginId)!;
    expect(origin.DomainName).toBe(EVENT_HUB_HOST);
    expect(origin.CustomOriginConfig).toEqual({ OriginProtocolPolicy: 'https-only', OriginSSLProtocols: ['TLSv1.2'] });
    // The event hub's own authentication decisions and Error responses pass through unchanged.
    expect(config.CustomErrorResponses).toBeUndefined();
  });

  test('the hosted Portal does not forward the event hub, and hosting adds no distribution, policy or firewall', () => {
    const portal = distribution('Portal');
    expect(portal.CacheBehaviors.map((b) => b.PathPattern)).not.toContain('/tmf-api/event/*');
    // The delivered set: one distribution and one response-headers policy per app, one web ACL.
    template.resourceCountIs('AWS::CloudFront::Distribution', 2);
    template.resourceCountIs('AWS::CloudFront::ResponseHeadersPolicy', 2);
    template.resourceCountIs('Custom::GalaxyWebFirewall', 1);
  });

  test('the Studio runtime config names the event hub base as its own origin', () => {
    expect(runtimeConfig('Studio')).toHaveProperty('VITE_EVENT_HUB_API_BASE_URL', '/');
    expect(runtimeConfig('Studio')).not.toHaveProperty('VITE_APPSYNC_EVENTS_URL');
  });

  test('the portal runtime config carries the live channel address only when the prop is passed', () => {
    expect(runtimeConfig('Portal')).not.toHaveProperty('VITE_APPSYNC_EVENTS_URL');
    expect(runtimeConfig('Portal', liveTemplate)).toEqual({
      ...PUBLIC_RUNTIME_CONFIG.Portal,
      VITE_APPSYNC_EVENTS_URL: PORTAL_LIVE_CHANNEL_URL,
    });
    // The live channel is the Portal's alone; Studio is unchanged by the prop.
    expect(runtimeConfig('Studio', liveTemplate)).toEqual(PUBLIC_RUNTIME_CONFIG.Studio);
    expect(runtimeConfig('Studio', liveTemplate)).not.toHaveProperty('VITE_APPSYNC_EVENTS_URL');
  });

  test('neither runtime config carries a publishing key, secret or token', () => {
    for (const tpl of [template, liveTemplate]) {
      for (const app of APPS) {
        const serialized = JSON.stringify(runtimeConfig(app, tpl));
        expect(serialized).not.toMatch(/secret|password|api[_-]?key|apikey|token|authorization/i);
        // AppSync publish keys start with `da2-`; the publish key stays in Secrets Manager.
        expect(serialized).not.toMatch(/da2-[a-z0-9]{8,}/i);
      }
    }
  });

  test('the live channel host is the one new connect-src entry: portal only, only when configured, host-limited', () => {
    const liveSource = `wss://${PORTAL_LIVE_CHANNEL_HOST}`;
    const portalLive = cspDirectives('Portal', liveTemplate);
    expect(portalLive['default-src']).toBe("'none'");
    expect(portalLive['script-src']).toBe("'self'");
    const liveSources = portalLive['connect-src'].split(' ');
    expect([...liveSources].sort()).toEqual(["'self'", SIGN_IN, DOCUMENTS_HOST, liveSource].sort());
    // Exactly one socket host, and no https origin for the same host (host-limited, RR-7).
    expect(liveSources.filter((s) => s.startsWith('wss://'))).toEqual([liveSource]);
    expect(liveSources.filter((s) => s.includes(PORTAL_LIVE_CHANNEL_HOST))).toEqual([liveSource]);
    expect(liveSources).not.toContain('*');

    // Without the prop the delivered connect-src stands and no socket host is allowed.
    const portalDefault = cspDirectives('Portal')['connect-src'].split(' ');
    expect([...portalDefault].sort()).toEqual(["'self'", SIGN_IN, DOCUMENTS_HOST].sort());
    expect(portalDefault.filter((s) => s.startsWith('wss://') || s.startsWith('ws://'))).toEqual([]);

    // Studio never connects to the Portal's live channel; it reaches the event hub on its own origin.
    const studioLive = cspDirectives('Studio', liveTemplate)['connect-src'].split(' ');
    expect([...studioLive].sort()).toEqual(["'self'", SIGN_IN].sort());
    expect(studioLive.filter((s) => s.startsWith('wss://'))).toEqual([]);
    expect(studioLive).not.toContain(EVENT_HUB_HOST);
  });

  test('a portal live channel address without the wss://<host>/event/realtime shape fails synthesis (ADV-4)', () => {
    const malformed = [
      '',
      'https://abc123.appsync-realtime-api.us-east-2.amazonaws.com/event/realtime',
      'ws://abc123.appsync-realtime-api.us-east-2.amazonaws.com/event/realtime',
      'wss://abc123.appsync-realtime-api.us-east-2.amazonaws.com',
      'wss://abc123.appsync-realtime-api.us-east-2.amazonaws.com/events/realtime',
      'wss://abc123.appsync-realtime-api.us-east-2.amazonaws.com/event/realtime?key=abc',
      'wss://abc123.appsync-realtime-api.us-east-2.amazonaws.com/event/realtime/extra',
    ];
    for (const value of malformed) {
      expect(() => buildTemplate(value)).toThrow(/portalLiveChannelUrl/);
    }
  });

  // Task 10.1: `infra/bin/galaxy.ts` passes the two props to the hosted stack
  // (D11, coordinator turn). Pinned here so the wiring is verified inside the
  // change's declared Writes.
  test('galaxy.ts wires the hosting stack to the event hub endpoint and the portal live channel', () => {
    const bin = fs.readFileSync(path.join(__dirname, '..', 'bin', 'galaxy.ts'), 'utf8');
    const call = bin.match(/new WebHostingStack\(app, 'Galaxy-dev-WebHosting', \{[\s\S]*?\n\}\);/);
    expect(call).not.toBeNull();
    const lines = call![0].split('\n');
    expect(lines).toContain('  eventHubApiEndpoint: eventHub.apiEndpoint,');
    expect(lines).toContain('  portalLiveChannelUrl: portalEvents.eventsRealtimeEndpoint,');
    // Each prop is passed exactly once in the file: two additive lines, nothing else.
    expect(bin.match(/eventHubApiEndpoint:/g)).toHaveLength(1);
    expect(bin.match(/portalLiveChannelUrl:/g)).toHaveLength(1);
  });
});
