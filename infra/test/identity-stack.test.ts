import * as fs from 'node:fs';
import * as os from 'node:os';
import * as path from 'node:path';
import * as cdk from 'aws-cdk-lib';
import { Template } from 'aws-cdk-lib/assertions';
import { IdentityStack } from '../lib/identity-stack';

/**
 * Identity stack tests (add-identity-access tasks 5.2–5.5). The stack is
 * instantiated with the Foundation outputs it consumes, then asserted via
 * Template.fromStack. Synth stages the Lambda assets (uv local bundling).
 */

const BASE = '/tmf-api/identityAccessManagement/v1';

// Synth once and reuse: the stack bundles three Python Lambdas (uv), so
// re-synthesizing per test would be needlessly slow. The template is read-only.
let cachedTemplate: Template | undefined;

function synthIdentity(): Template {
  if (cachedTemplate) {
    return cachedTemplate;
  }
  const app = new cdk.App({
    outdir: fs.mkdtempSync(path.join(os.tmpdir(), 'galaxy-identity-test-')),
  });
  cdk.Tags.of(app).add('project', 'galaxy');
  cdk.Tags.of(app).add('env', 'dev');
  const stack = new IdentityStack(app, 'Galaxy-dev-Identity', {
    env: { account: '123456789012', region: 'us-east-2' },
    dsqlClusterEndpoint: 'cluster-endpoint.example',
    dsqlClusterArn: 'arn:aws:dsql:us-east-2:123456789012:cluster/abc123',
    idempotencyTableName: 'galaxy-idempotency',
  });
  cachedTemplate = Template.fromStack(stack);
  return cachedTemplate;
}

describe('IdentityStack — Cognito (5.2)', () => {
  test('user pool galaxy-dev-users with email auto-verify and MFA off', () => {
    const template = synthIdentity();
    template.hasResourceProperties('AWS::Cognito::UserPool', {
      UserPoolName: 'galaxy-dev-users',
      AutoVerifiedAttributes: ['email'],
      MfaConfiguration: 'OFF',
    });
  });

  test('PKCE client is public, authorization-code grant, correct scopes and token lifetimes', () => {
    const template = synthIdentity();
    template.hasResourceProperties('AWS::Cognito::UserPoolClient', {
      ClientName: 'galaxy-dev-web',
      GenerateSecret: false,
      AllowedOAuthFlows: ['code'],
      PreventUserExistenceErrors: 'ENABLED',
      // Token lifetimes bound the deactivation / role-removal windows (TM-03).
      AccessTokenValidity: 60,
      IdTokenValidity: 60,
      RefreshTokenValidity: 30 * 24 * 60, // 30 days, in minutes
      TokenValidityUnits: {
        AccessToken: 'minutes',
        IdToken: 'minutes',
        RefreshToken: 'minutes',
      },
    });
    // Scopes: openid + email + profile (order-independent).
    const clients = template.findResources('AWS::Cognito::UserPoolClient');
    const client = Object.values(clients)[0];
    const scopes = (client.Properties as { AllowedOAuthScopes?: string[] }).AllowedOAuthScopes ?? [];
    expect(new Set(scopes)).toEqual(new Set(['openid', 'email', 'profile']));
  });

  test('seeded groups admin and customerProjectManager exist', () => {
    const template = synthIdentity();
    const groups = template.findResources('AWS::Cognito::UserPoolGroup');
    const names = Object.values(groups).map(
      (g) => (g.Properties as { GroupName: string }).GroupName,
    );
    expect(names).toContain('admin');
    expect(names).toContain('customerProjectManager');
  });

  test('the orderOperations group is created additively (add-party-account 8.1, D6)', () => {
    // The delivered eventOperator pattern: the Cognito group is declarative;
    // the matching identity_role row is seeded by the
    // Custom::GalaxyOrderOperationsSeed resource below.
    synthIdentity().hasResourceProperties('AWS::Cognito::UserPoolGroup', {
      GroupName: 'orderOperations',
    });
  });
});

describe('IdentityStack — Verified Permissions (5.4)', () => {
  test('policy store with validation OFF and a Cedar schema', () => {
    const template = synthIdentity();
    template.hasResourceProperties('AWS::VerifiedPermissions::PolicyStore', {
      ValidationSettings: { Mode: 'OFF' },
    });
  });

  test('the four Cedar policies are created', () => {
    const template = synthIdentity();
    const policies = template.findResources('AWS::VerifiedPermissions::Policy');
    expect(Object.keys(policies)).toHaveLength(4);
    const statements = Object.values(policies).map(
      (p) =>
        (p.Properties as { Definition?: { Static?: { Statement?: string } } }).Definition?.Static
          ?.Statement ?? '',
    );
    expect(statements.some((s) => s.includes('principal.roles.contains("admin")'))).toBe(true);
    expect(statements.some((s) => s.includes('context.assignedCustomers.contains'))).toBe(true);
    expect(statements.some((s) => s.includes('principal is Client'))).toBe(true);
    // ICA-08: the role-keyed policies are guarded on the principal type, so a
    // Client (M2M) principal never triggers a Cedar evaluation error on
    // `principal.roles` (which Client entities lack) — M2M decisions stay ALLOW
    // instead of failing closed with a 503.
    const roleKeyed = statements.filter((s) => s.includes('principal.roles.contains'));
    expect(roleKeyed.length).toBe(3);
    for (const statement of roleKeyed) {
      expect(statement).toContain('principal is User');
    }
    // DEPLOY FIX (add-identity-access group 9): the Verified Permissions API
    // requires the policy `name` to carry the `name/` prefix, and the Cedar
    // action reference must quote the action id as an entity uid. Regression
    // guards for the two rollback causes seen at deploy.
    for (const [id, policy] of Object.entries(policies)) {
      const name = (policy.Properties as { Name?: string }).Name;
      expect(name).toBe(`name/${id}`);
    }
    const actionStatements = statements.filter((s) => s.includes('action =='));
    expect(actionStatements.length).toBe(3);
    for (const statement of actionStatements) {
      expect(statement).toMatch(/GalaxyIdentity::Action::"[a-zA-Z]+"/);
      expect(statement).not.toMatch(/GalaxyIdentity::Action::[a-zA-Z]/);
    }
  });
});

describe('IdentityStack — HTTP API routes (5.5)', () => {
  test('every contract route is wired to the identity Lambda', () => {
    const template = synthIdentity();
    const routes = template.findResources('AWS::ApiGatewayV2::Route');
    const routeKeys = new Set(
      Object.values(routes).map((r) => (r.Properties as { RouteKey: string }).RouteKey),
    );
    const expected = [
      `GET ${BASE}/role`,
      `POST ${BASE}/role`,
      `GET ${BASE}/role/{id}`,
      `PATCH ${BASE}/role/{id}`,
      `GET ${BASE}/userRole`,
      `POST ${BASE}/userRole`,
      `GET ${BASE}/userRole/{id}`,
      `DELETE ${BASE}/userRole/{id}`,
      `GET ${BASE}/user`,
      `GET ${BASE}/user/{id}`,
      `POST ${BASE}/user/{id}/deactivate`,
      `GET ${BASE}/customerAssignment`,
      `POST ${BASE}/customerAssignment`,
      `GET ${BASE}/customerAssignment/{id}`,
      `DELETE ${BASE}/customerAssignment/{id}`,
      `GET ${BASE}/auditEntry`,
      `GET ${BASE}/auditEntry/{id}`,
      `GET ${BASE}/demoCustomer`,
      `GET ${BASE}/demoCustomer/{id}`,
      `GET ${BASE}/demoCustomerRecord`,
      `GET ${BASE}/demoCustomerRecord/{id}`,
    ];
    for (const key of expected) {
      expect(routeKeys.has(key)).toBe(true);
    }
    expect(routeKeys.size).toBe(expected.length);
  });

  test('the identity API has no gateway authorizer (handler-side auth)', () => {
    const template = synthIdentity();
    // No JWT authorizer is configured on the API (the seam is deliberately unset).
    const authorizers = template.findResources('AWS::ApiGatewayV2::Authorizer');
    expect(Object.keys(authorizers)).toHaveLength(0);
  });
});

describe('IdentityStack — custom resources (5.3, 5.6)', () => {
  test('M2M-provisioning and seed custom resources are created', () => {
    const template = synthIdentity();
    // The custom resources declare explicit CFN resource types.
    const m2m = template.findResources('Custom::GalaxyM2MClient');
    const seed = template.findResources('Custom::GalaxySeed');
    expect(Object.keys(m2m)).toHaveLength(1);
    expect(Object.keys(seed)).toHaveLength(1);
    // The M2M custom resource is wired to the user pool and the M2M client name.
    const m2mProps = Object.values(m2m)[0].Properties as Record<string, unknown>;
    expect(m2mProps.ClientName).toBe('galaxy-dev-m2m');
    expect(m2mProps.SecretName).toBe('galaxy/dev/identity/m2m-client-secret');
  });

  test('the identity Lambda never sets GALAXY_POLICY_FORCE_FAIL (TM-20)', () => {
    const template = synthIdentity();
    const fns = template.findResources('AWS::Lambda::Function');
    for (const fn of Object.values(fns)) {
      const vars =
        (fn.Properties as { Environment?: { Variables?: Record<string, string> } }).Environment
          ?.Variables ?? {};
      expect(vars).not.toHaveProperty('GALAXY_POLICY_FORCE_FAIL');
    }
  });

  test('the identity Lambda receives the documented configuration env vars', () => {
    const template = synthIdentity();
    const fns = template.findResources('AWS::Lambda::Function');
    // Find the identity-access handler Lambda (handler module identity_access.router).
    let found = false;
    for (const fn of Object.values(fns)) {
      const handler = (fn.Properties as { Handler?: string }).Handler ?? '';
      if (!handler.startsWith('identity_access.router')) continue;
      found = true;
      const vars =
        (fn.Properties as { Environment?: { Variables?: Record<string, string> } }).Environment
          ?.Variables ?? {};
      expect(vars.GALAXY_DSQL_HOST).toBeDefined();
      expect(vars.GALAXY_VP_POLICY_STORE_ID).toBeDefined();
      expect(vars.GALAXY_AUTH_ISSUER).toBeDefined();
      expect(vars.GALAXY_AUTH_JWKS_URL).toBeDefined();
      expect(vars.GALAXY_AUTH_AUDIENCE).toBeDefined();
      expect(vars.IDEMPOTENCY_TABLE_NAME).toBe('galaxy-idempotency');
      // test-3: Powertools requires a metrics namespace; without it the EMF
      // set serialization 500s on ~every 100th warm invocation.
      expect(vars.POWERTOOLS_METRICS_NAMESPACE).toBe('Galaxy');
    }
    expect(found).toBe(true);
  });

  test('every Galaxy Python Lambda sets POWERTOOLS_METRICS_NAMESPACE (test-3)', () => {
    const template = synthIdentity();
    const fns = template.findResources('AWS::Lambda::Function');
    let pythonCount = 0;
    for (const fn of Object.values(fns)) {
      const props = fn.Properties as { Handler?: string; Runtime?: string };
      // Only the Galaxy Python functions (not the Node Provider-framework
      // internals, which do not use Powertools).
      if (!/^galaxy_/.test(props.Handler ?? '') && !props.Handler?.startsWith('identity_access.')) {
        continue;
      }
      pythonCount += 1;
      const vars =
        (fn.Properties as { Environment?: { Variables?: Record<string, string> } }).Environment
          ?.Variables ?? {};
      expect(vars.POWERTOOLS_METRICS_NAMESPACE).toBe('Galaxy');
    }
    // The stack carries five Galaxy Python Lambdas: identity router,
    // m2m-provisioner, migrations (ICA-02), seed, and the order-operations
    // role seed (add-party-account 8.1).
    expect(pythonCount).toBe(5);
  });

  test('the seed custom resource depends on the migrations custom resource (ICA-02)', () => {
    const template = synthIdentity();
    // The migrations custom resource applies the identity_* DSQL migrations;
    // the seed inserts identity_* rows but creates no tables, so CFN must
    // complete the migrations before the seed starts (explicit DependsOn).
    const migrations = template.findResources('Custom::GalaxyMigrations');
    const seed = template.findResources('Custom::GalaxySeed');
    expect(Object.keys(migrations)).toHaveLength(1);
    expect(Object.keys(seed)).toHaveLength(1);

    const migrationsIds = new Set(Object.keys(migrations));
    const [seedId, seedResource] = Object.entries(seed)[0];
    const dependsOn = (seedResource.DependsOn ?? []) as string[];
    expect(dependsOn.some((id) => migrationsIds.has(id))).toBe(true);
    // The dependency is on the migrations resource, not on itself.
    expect(dependsOn).not.toContain(seedId);
  });

  test('the migrations Lambda connects to the DSQL cluster (ICA-02)', () => {
    const template = synthIdentity();
    const fns = template.findResources('AWS::Lambda::Function');
    let found = false;
    for (const fn of Object.values(fns)) {
      const handler = (fn.Properties as { Handler?: string }).Handler ?? '';
      if (handler !== 'galaxy_migrations.handler.lambda_handler') continue;
      found = true;
      const vars =
        (fn.Properties as { Environment?: { Variables?: Record<string, string> } }).Environment
          ?.Variables ?? {};
      expect(vars.GALAXY_DSQL_HOST).toBe('cluster-endpoint.example');
      expect(vars.GALAXY_DSQL_REGION).toBe('us-east-2');
      expect(vars.GALAXY_DSQL_USER).toBe('admin');
    }
    expect(found).toBe(true);
  });
});

describe('IdentityStack — Cedar reference schema (add-service-catalog 6.3, TM-SC-5)', () => {
  test('registers GalaxyIdentity::Action manageServiceCatalog (User principals only)', () => {
    const schemas = synthIdentity().findResources('AWS::VerifiedPermissions::PolicyStore');
    const store = Object.values(schemas)[0].Properties as {
      Schema?: { CedarJson?: string };
    };
    const schema = JSON.parse(store.Schema?.CedarJson ?? '{}') as {
      GalaxyIdentity: {
        actions: Record<string, { appliesTo: { principalTypes: string[]; resourceTypes: string[] } }>;
        entityTypes: Record<string, unknown>;
      };
    };
    const action = schema.GalaxyIdentity.actions.manageServiceCatalog;
    expect(action).toBeDefined();
    expect(action.appliesTo.principalTypes).toEqual(['User']);
    for (const r of action.appliesTo.resourceTypes) {
      expect(schema.GalaxyIdentity.entityTypes).toHaveProperty(r);
    }
  });

  test('registers GalaxyIdentity::Action manageProductOrder (add-product-ordering 7.1)', () => {
    // TM-SC-5 pattern: the product-order intake action. Both principal kinds
    // apply — the CPQ simulator's M2M client (granted by the ProductOrdering
    // stack's client-id-pinned orderIntakeProductOrder policy) and users
    // (admins via the delivered blanket permit). The resource type matches the
    // delivered service's `resource="ProductOrder"` (orders.py _MANAGE_RESOURCE).
    const schemas = synthIdentity().findResources('AWS::VerifiedPermissions::PolicyStore');
    const store = Object.values(schemas)[0].Properties as {
      Schema?: { CedarJson?: string };
    };
    const schema = JSON.parse(store.Schema?.CedarJson ?? '{}') as {
      GalaxyIdentity: {
        actions: Record<string, { appliesTo: { principalTypes: string[]; resourceTypes: string[] } }>;
        entityTypes: Record<string, unknown>;
      };
    };
    const action = schema.GalaxyIdentity.actions.manageProductOrder;
    expect(action).toBeDefined();
    expect(action.appliesTo.principalTypes).toEqual(['User', 'Client']);
    expect(action.appliesTo.resourceTypes).toEqual(['ProductOrder']);
    for (const r of action.appliesTo.resourceTypes) {
      expect(schema.GalaxyIdentity.entityTypes).toHaveProperty(r);
    }
  });

  test('registers GalaxyIdentity::Action manageServiceOrder (add-service-ordering 7.1)', () => {
    // TM-SC-5 pattern: the service-order mutation action. Both principal kinds
    // apply — the service-ordering M2M client (granted by the ServiceOrdering
    // stack's client-id-pinned serviceOrderingCommand policy) and users
    // (admins via the delivered blanket permit). The resource type matches the
    // delivered service's `resource="ServiceOrder"` (design › §5).
    const schemas = synthIdentity().findResources('AWS::VerifiedPermissions::PolicyStore');
    const store = Object.values(schemas)[0].Properties as {
      Schema?: { CedarJson?: string };
    };
    const schema = JSON.parse(store.Schema?.CedarJson ?? '{}') as {
      GalaxyIdentity: {
        actions: Record<string, { appliesTo: { principalTypes: string[]; resourceTypes: string[] } }>;
        entityTypes: Record<string, unknown>;
      };
    };
    const action = schema.GalaxyIdentity.actions.manageServiceOrder;
    expect(action).toBeDefined();
    expect(action.appliesTo.principalTypes).toEqual(['User', 'Client']);
    expect(action.appliesTo.resourceTypes).toEqual(['ServiceOrder']);
    for (const r of action.appliesTo.resourceTypes) {
      expect(schema.GalaxyIdentity.entityTypes).toHaveProperty(r);
    }
  });
});

describe('IdentityStack — party-account schema + role seed (add-party-account 8.1)', () => {
  /** The Cedar reference schema from the policy store. */
  function cedarSchema(): {
    GalaxyIdentity: {
      actions: Record<
        string,
        { appliesTo: { principalTypes: string[]; resourceTypes: string[] } }
      >;
      entityTypes: Record<string, unknown>;
    };
  } {
    const schemas = synthIdentity().findResources('AWS::VerifiedPermissions::PolicyStore');
    const store = Object.values(schemas)[0].Properties as { Schema?: { CedarJson?: string } };
    return JSON.parse(store.Schema?.CedarJson ?? '{}');
  }

  test('registers GalaxyIdentity::Action readPartyData (User + Client principals)', () => {
    // TM-PA-01: resolveReferenceByExternalId is per-item readPartyData-gated;
    // the product-ordering M2M client passes via the named-Client permit, so
    // the action applies to BOTH principal kinds.
    const action = cedarSchema().GalaxyIdentity.actions.readPartyData;
    expect(action).toBeDefined();
    expect(action.appliesTo.principalTypes).toEqual(['User', 'Client']);
    expect(action.appliesTo.resourceTypes).toEqual(['PartyCollection', 'PartyRecord']);
    for (const r of action.appliesTo.resourceTypes) {
      expect(cedarSchema().GalaxyIdentity.entityTypes).toHaveProperty(r);
    }
  });

  test('registers GalaxyIdentity::Action recordPartyInteraction (User principals)', () => {
    const action = cedarSchema().GalaxyIdentity.actions.recordPartyInteraction;
    expect(action).toBeDefined();
    expect(action.appliesTo.principalTypes).toEqual(['User']);
    expect(action.appliesTo.resourceTypes).toEqual(['PartyInteraction']);
    expect(cedarSchema().GalaxyIdentity.entityTypes).toHaveProperty('PartyInteraction');
  });

  test('registers GalaxyIdentity::Action triggerReferenceSync (User principals)', () => {
    const action = cedarSchema().GalaxyIdentity.actions.triggerReferenceSync;
    expect(action).toBeDefined();
    expect(action.appliesTo.principalTypes).toEqual(['User']);
    expect(action.appliesTo.resourceTypes).toEqual(['PartyReferenceSync']);
    expect(cedarSchema().GalaxyIdentity.entityTypes).toHaveProperty('PartyReferenceSync');
  });

  test('the orderOperations identity_role seed custom resource is created (D6)', () => {
    // The delivered eventOperator pattern: the Cognito group is declarative
    // (asserted above); this custom resource seeds the identity_role row
    // (is_system = true) via the order-operations-seed asset.
    const seeds = synthIdentity().findResources('Custom::GalaxyOrderOperationsSeed');
    expect(Object.keys(seeds)).toHaveLength(1);
    const functions = synthIdentity().findResources('AWS::Lambda::Function');
    const handlers = Object.values(functions).map(
      (f) => (f.Properties as { Handler?: string }).Handler ?? '',
    );
    expect(handlers).toContain('galaxy_order_operations_seed.handler.lambda_handler');
  });
});
