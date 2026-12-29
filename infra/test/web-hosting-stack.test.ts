import * as fs from 'node:fs';
import * as os from 'node:os';
import * as path from 'node:path';
import * as cdk from 'aws-cdk-lib';
import { Match, Template } from 'aws-cdk-lib/assertions';
import { WebHostingStack, builtApp } from '../lib/web-hosting-stack';
import { PORTAL_ORIGIN, STUDIO_ORIGIN } from '../lib/web-origins';

/** Hosting of the two web apps (add-web-hosting, ADR-0048). */

const api = (name: string) => `https://${name}.execute-api.us-east-2.amazonaws.com`;
const placeholder = path.join(__dirname, '..', 'assets', 'app-not-built');

const template = (() => {
  const app = new cdk.App({ outdir: fs.mkdtempSync(path.join(os.tmpdir(), 'galaxy-web-hosting-test-')) });
  const stack = new WebHostingStack(app, 'Galaxy-dev-WebHosting', {
    env: { account: '123456789012', region: 'us-east-2' },
    apis: {
      projectManagement: api('pm'),
      identityAccess: api('identity'),
      productOrdering: api('ordering'),
      orchestration: api('orchestration'),
      productCatalog: api('products'),
      serviceCatalog: api('services'),
    },
    webClientClientId: 'web-client-id',
    documentsBucketName: 'documents-bucket',
    studioDist: placeholder,
    portalDist: placeholder,
  });
  return Template.fromStack(stack);
})();

type Distribution = {
  Properties: {
    DistributionConfig: {
      Comment: string;
      CacheBehaviors: { PathPattern: string }[];
      CustomErrorResponses?: unknown;
      WebACLId: unknown;
    };
  };
};
const distribution = (comment: string) =>
  (Object.values(template.findResources('AWS::CloudFront::Distribution')) as Distribution[]).find((d) =>
    d.Properties.DistributionConfig.Comment.includes(comment),
  )!.Properties.DistributionConfig;

test('each app forwards only the API paths it calls', () => {
  const paths = (app: string) => distribution(app).CacheBehaviors.map((b) => b.PathPattern).sort();
  expect(paths('Studio')).toEqual([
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
  for (const app of ['Studio', 'Portal']) {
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
