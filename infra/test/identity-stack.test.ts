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
 *
 * NOTE (add-notification-service task 8.4; board m-2029): the identity-access
 * HTTP API (routes, handler env, authorizer seam) moved to
 * `Galaxy-dev-IdentityAccess` — those assertions live in
 * identity-access-stack.test.ts now.
 */

// Synth once and reuse: the stack bundles four Python Lambdas (uv), so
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

  test('seeded groups admin, customerProjectManager and integrationEngineer exist', () => {
    const template = synthIdentity();
    const groups = template.findResources('AWS::Cognito::UserPoolGroup');
    const names = Object.values(groups).map(
      (g) => (g.Properties as { GroupName: string }).GroupName,
    );
    expect(names).toContain('admin');
    expect(names).toContain('customerProjectManager');
    // add-integration-hub (task 7.1): additive to the delivered set.
    expect(names).toContain('integrationEngineer');
  });

  test('the orderOperations group is created additively (add-party-account 8.1, D6)', () => {
    // The delivered eventOperator pattern: the Cognito group is declarative;
    // the matching identity_role row is seeded by the
    // Custom::GalaxyOrderOperationsSeed resource below.
    synthIdentity().hasResourceProperties('AWS::Cognito::UserPoolGroup', {
      GroupName: 'orderOperations',
    });
  });

  test('the programManager and internalReadOnly groups seed additively (task 11.1, D11)', () => {
    // add-pm-assignment-and-checklists task 11.1 (design › D11; Security and
    // IAM › IAM): the two new role groups seed through the identity stack's
    // declarative group mechanism (the delivered integrationEngineer /
    // orderOperations pattern) under the exact camelCase role identifiers the
    // spec and the role-keyed Cedar policies use (no hyphenated aliases,
    // m-2971). Group membership populates the token's `cognito:groups` claim,
    // and the TMF672 `role` resource maps 1:1 to these groups.
    const template = synthIdentity();
    const groups = template.findResources('AWS::Cognito::UserPoolGroup');
    const names = Object.values(groups).map(
      (g) => (g.Properties as { GroupName: string }).GroupName,
    );
    expect(names).toContain('programManager');
    expect(names).toContain('internalReadOnly');
    // Exact camelCase identifiers — never the hyphenated aliases.
    expect(names).not.toContain('program-manager');
    expect(names).not.toContain('internal-read-only');
  });
});

describe('IdentityStack — Verified Permissions (5.4)', () => {
  test('policy store with validation OFF and a Cedar schema', () => {
    const template = synthIdentity();
    template.hasResourceProperties('AWS::VerifiedPermissions::PolicyStore', {
      ValidationSettings: { Mode: 'OFF' },
    });
  });

  test('the twenty-three Cedar policies are created', () => {
    const template = synthIdentity();
    const policies = template.findResources('AWS::VerifiedPermissions::Policy');
    // Ten delivered policies plus the two additive integrationEngineer
    // capability-routing policies (add-capability-registry task 1.7),
    // setProductOrderCommitmentDateAccess (add-four-date-model 5.1), the
    // five order-read permits (scope-order-reads-to-assigned-customers 5.1)
    // and the five additive user-group permits (add-user-groups 5.1).
    expect(Object.keys(policies)).toHaveLength(23);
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
    // Eight delivered role-keyed policies plus capabilityRoutingManage and
    // capabilityRoutingRead (add-capability-registry task 1.7),
    // setProductOrderCommitmentDateAccess (add-four-date-model 5.1) and the
    // four new role-keyed order-read permits (orderReadClient has no roles).
    // The five additive user-group permits (add-user-groups 5.1) carry no
    // principal.roles check, so the role-keyed count is unchanged.
    expect(roleKeyed.length).toBe(15);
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
    // Eight delivered plus capabilityRoutingManage (capabilityRoutingRead uses
    // `action in [...]`, add-capability-registry task 1.7),
    // setProductOrderCommitmentDateAccess (add-four-date-model 5.1), the two
    // scoped record permits (the other three order-read permits use `action in`)
    // and the five additive user-group permits (add-user-groups 5.1).
    expect(actionStatements.length).toBe(17);
    for (const statement of actionStatements) {
      expect(statement).toMatch(/GalaxyIdentity::Action::"[a-zA-Z]+"/);
      expect(statement).not.toMatch(/GalaxyIdentity::Action::[a-zA-Z]/);
    }
  });

  test('the any-authenticated readModelRegistry permit is created (add-model-registry 6.1)', () => {
    // design › §10 / D11/R3: profile/binding reads + resolution for ANY
    // authenticated User or Client — no role guard, no client pin (the
    // narrowing option was recorded not taken). The four admin actions get NO
    // permit here (adminFullAccess blanket only; a Client denies → 403).
    const template = synthIdentity();
    const policies = template.findResources('AWS::VerifiedPermissions::Policy');
    const policy = Object.values(policies).find(
      (p) =>
        (p.Properties as { Name?: string }).Name === 'name/modelRegistryRead',
    );
    expect(policy).toBeDefined();
    const statement =
      (policy?.Properties as { Definition?: { Static?: { Statement?: string } } }).Definition
        ?.Static?.Statement ?? '';
    expect(statement).toBe(
      'permit(principal, action == GalaxyIdentity::Action::"readModelRegistry", resource);',
    );
    // No admin action is permitted anywhere in the Identity stack (they ride
    // the adminFullAccess blanket; a non-admin/Client denies → 403).
    const statements = Object.values(policies).map(
      (p) =>
        (p.Properties as { Definition?: { Static?: { Statement?: string } } }).Definition?.Static
          ?.Statement ?? '',
    );
    for (const adminAction of [
      'manageModelProfile',
      'manageAgentModelBinding',
      'testModelProfile',
      'readModelRegistryAudit',
    ]) {
      expect(statements.some((s) => s.includes(`"${adminAction}"`))).toBe(false);
    }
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

  test('every Galaxy Python Lambda sets POWERTOOLS_METRICS_NAMESPACE (test-3)', () => {
    const template = synthIdentity();
    const fns = template.findResources('AWS::Lambda::Function');
    let pythonCount = 0;
    for (const fn of Object.values(fns)) {
      const props = fn.Properties as { Handler?: string; Runtime?: string };
      // Only the Galaxy Python functions (not the Node Provider-framework
      // internals, which do not use Powertools).
      if (!/^galaxy_/.test(props.Handler ?? '')) {
        continue;
      }
      pythonCount += 1;
      const vars =
        (fn.Properties as { Environment?: { Variables?: Record<string, string> } }).Environment
          ?.Variables ?? {};
      expect(vars.POWERTOOLS_METRICS_NAMESPACE).toBe('Galaxy');
    }
    // The stack carries four Galaxy Python Lambdas: m2m-provisioner,
    // migrations (ICA-02), seed, and the order-operations role seed
    // (add-party-account 8.1). The identity-access router Lambda moved to
    // Galaxy-dev-IdentityAccess (add-notification-service task 8.4; board
    // m-2029) — asserted in identity-access-stack.test.ts.
    expect(pythonCount).toBe(4);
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

  test('registers GalaxyIdentity::Action manageIntakeRules (add-intake-routing-and-agreement 7.1)', () => {
    // design › Security and IAM: the intake-rule configuration action. User
    // principals ONLY (catalogManager via the ProductOrdering stack's
    // catalogManagerManageIntakeRules permit; admins via the delivered blanket
    // permit; a customer-project-manager gets no permit → implicit deny →
    // 403). Rule reads are auth-only (no action). The resource types match
    // the design's appliesTo.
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
    const action = schema.GalaxyIdentity.actions.manageIntakeRules;
    expect(action).toBeDefined();
    expect(action.appliesTo.principalTypes).toEqual(['User']);
    expect(action.appliesTo.resourceTypes).toEqual([
      'IntakeRoutingRule',
      'ContractedValueValidationRule',
    ]);
    for (const r of action.appliesTo.resourceTypes) {
      expect(schema.GalaxyIdentity.entityTypes).toHaveProperty(r);
    }
  });

  test('registers the four integration-hub actions (add-integration-hub 7.1, F-01)', () => {
    // design › D11 / §8.1: manageIntegrationSystem + manageMapping (commands)
    // and viewIntegrationSystem + viewMapping (reads — F-01). User principals
    // only; the resource types match the router's Cedar `resource=` strings.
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
    const expected: Array<[string, string]> = [
      ['manageIntegrationSystem', 'IntegrationSystem'],
      ['manageMapping', 'Mapping'],
      ['viewIntegrationSystem', 'IntegrationSystem'],
      ['viewMapping', 'Mapping'],
    ];
    for (const [name, resourceType] of expected) {
      const action = schema.GalaxyIdentity.actions[name];
      expect(action).toBeDefined();
      expect(action.appliesTo.principalTypes).toEqual(['User']);
      expect(action.appliesTo.resourceTypes).toEqual([resourceType]);
      expect(schema.GalaxyIdentity.entityTypes).toHaveProperty(resourceType);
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

  test('registers GalaxyIdentity::Action submitInventoryUpdate (add-inventory-sync 8.1)', () => {
    // TM-SC-5 pattern: the inventory-update lifecycle action. Both principal
    // kinds apply — the order-operations role AND the pinned submitter system
    // client(s) (the InventorySync stack's inventorySubmitUpdate policy). The
    // resource type matches the delivered service's
    // `resource="InventoryUpdate"` (design › §5 authorize() call).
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
    const action = schema.GalaxyIdentity.actions.submitInventoryUpdate;
    expect(action).toBeDefined();
    expect(action.appliesTo.principalTypes).toEqual(['User', 'Client']);
    expect(action.appliesTo.resourceTypes).toEqual(['InventoryUpdate']);
    for (const r of action.appliesTo.resourceTypes) {
      expect(schema.GalaxyIdentity.entityTypes).toHaveProperty(r);
    }
  });

  test('registers GalaxyIdentity::Action manageInventoryAssignment (User principals only — system clients excluded)', () => {
    // TM-SC-5 pattern: the assignment-management action. Admin and
    // order-operations ONLY — system clients are DELIBERATELY EXCLUDED (a
    // machine never repoints a source of truth; design › §5/§11), hence
    // ['User'] only. The resource type matches the delivered service's
    // `resource="InventoryAssignment"`.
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
    const action = schema.GalaxyIdentity.actions.manageInventoryAssignment;
    expect(action).toBeDefined();
    expect(action.appliesTo.principalTypes).toEqual(['User']);
    expect(action.appliesTo.resourceTypes).toEqual(['InventoryAssignment']);
    for (const r of action.appliesTo.resourceTypes) {
      expect(schema.GalaxyIdentity.entityTypes).toHaveProperty(r);
    }
  });

  test('registers GalaxyIdentity::Action readProjectData (add-project-management-core 7.1, design §5)', () => {
    // The project-data read action. Users only — PMs via the
    // projectManagementReadCollection / projectManagementReadAssignedRecord
    // permits (the ProjectManagement stack's CfnPolicies), admins via the
    // delivered blanket permit. The project-management M2M client is
    // deliberately NOT granted it (it publishes, it does not read). The
    // resource types match the delivered service's
    // `resource="ProjectCollection"` / `"ProjectRecord"` decisions.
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
    const action = schema.GalaxyIdentity.actions.readProjectData;
    expect(action).toBeDefined();
    // add-notification-service task 8.2: principalTypes gains 'Client' — the
    // notifications M2M client reads project-task/customerProject data (the
    // deadline sweep), pinned by the Notifications stack's
    // notificationsProjectRead named-Client permit (board m-1143).
    expect(action.appliesTo.principalTypes).toEqual(['User', 'Client']);
    // add-pm-assignment-and-checklists (task 11.2): readProjectData also
    // applies to UnassignedQueue — the queue read authorizes readProjectData
    // on that resource type (the UnassignedQueue permit in the
    // project-management stack).
    // add-pm-assignment-and-checklists (task 11.8; m-3426 (b) / decision
    // m-3527): MyFollowUps joins readProjectData's resourceTypes — the
    // role-free own-follow-ups permit authorizes readProjectData on it for
    // every signed-in User.
    // assign-projects-through-user-groups (task 6.1; design › Security and
    // IAM › Cedar reference schema): GroupQueue joins readProjectData's
    // resourceTypes — the project-management GroupQueue read permits
    // authorize readProjectData on it, appended after MyFollowUps keeping the
    // delivered order (the pinned drift fragment in
    // tests/security/test_pm_assignment_policy.py matches this array).
    expect(action.appliesTo.resourceTypes).toEqual([
      'ProjectCollection',
      'ProjectRecord',
      'UnassignedQueue',
      'MyFollowUps',
      'GroupQueue',
    ]);
    for (const r of action.appliesTo.resourceTypes) {
      expect(schema.GalaxyIdentity.entityTypes).toHaveProperty(r);
    }
    // 11.8: MyFollowUps is a declared entity type (the reference schema is
    // self-consistent; the handler passes resource="MyFollowUps").
    expect(schema.GalaxyIdentity.entityTypes).toHaveProperty('MyFollowUps');
  });

  test('registers GalaxyIdentity::Action manageProjectData (add-project-management-core 7.1, design §5)', () => {
    // The project-data write action — PM and order-operations, scoped to
    // assigned customers by the projectManagementManageRecord permit. The
    // M2M client is deliberately NOT granted it (the consumer runs no Cedar
    // step — AR-1); User principals only.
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
    const action = schema.GalaxyIdentity.actions.manageProjectData;
    expect(action).toBeDefined();
    expect(action.appliesTo.principalTypes).toEqual(['User']);
    expect(action.appliesTo.resourceTypes).toEqual(['ProjectRecord']);
    for (const r of action.appliesTo.resourceTypes) {
      expect(schema.GalaxyIdentity.entityTypes).toHaveProperty(r);
    }
  });

  test('registers the two billing-instruction actions (add-nrm-simulator-and-billing-bridge 8.1, TM-SC-5)', () => {
    // design › D10: submitBillingInstruction gates instruction creation and
    // manageBillingInstruction gates cancellation — both granted to the
    // order-operations role AND to system clients (the BillingBridge stack's
    // client-id-pinned policies), hence ['User', 'Client']. The retry
    // user-only restriction is a handler-side cognito:groups check, not a
    // schema gate. The resource type matches the delivered service's
    // `resource="BillingInstruction"` decisions.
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
    for (const name of ['submitBillingInstruction', 'manageBillingInstruction']) {
      const action = schema.GalaxyIdentity.actions[name];
      expect(action).toBeDefined();
      expect(action.appliesTo.principalTypes).toEqual(['User', 'Client']);
      expect(action.appliesTo.resourceTypes).toEqual(['BillingInstruction']);
      expect(schema.GalaxyIdentity.entityTypes).toHaveProperty('BillingInstruction');
    }
  });

  test('registers the five model-registry actions (add-model-registry 6.1)', () => {
    // design › §10: readModelRegistry applies to BOTH principal kinds (the
    // any-authenticated permit name/modelRegistryRead — D11/R3); the four
    // admin actions are User-only (a Client gets no permit → implicit deny →
    // 403; admins ride the delivered adminFullAccess blanket). Resource types
    // match the delivered service's Cedar `resource=` strings.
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
    const expected: Record<string, { principals: string[]; resources: string[] }> = {
      readModelRegistry: { principals: ['User', 'Client'], resources: ['ModelProfile', 'AgentModelBinding'] },
      manageModelProfile: { principals: ['User'], resources: ['ModelProfile'] },
      manageAgentModelBinding: { principals: ['User'], resources: ['AgentModelBinding'] },
      testModelProfile: { principals: ['User'], resources: ['ModelProfile'] },
      readModelRegistryAudit: { principals: ['User'], resources: ['ModelRegistryAudit'] },
    };
    for (const [name, spec] of Object.entries(expected)) {
      const action = schema.GalaxyIdentity.actions[name];
      expect(action).toBeDefined();
      expect(action.appliesTo.principalTypes).toEqual(spec.principals);
      expect(action.appliesTo.resourceTypes).toEqual(spec.resources);
      for (const r of action.appliesTo.resourceTypes) {
        expect(schema.GalaxyIdentity.entityTypes).toHaveProperty(r);
      }
    }
  });

  test('registers the two orchestration actions (add-orchestration 7.1, m-1129/TM-ORCH-01)', () => {
    // design › D14 / Migration Plan 2: orchestrationCommand (order-operations
    // write) and the NEW read action viewOrchestrationData (every read on the
    // TMF701 surface + the falloutTask resource). User principals only — the
    // orchestration M2M client publishes/reports, it never calls the API.
    // Resource types match the backend's authorize() resource= strings (task
    // 4.1; the design does not pin them — the role-keyed policies use the
    // bare `resource` slot, so they match any of these types).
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
    const expected: Record<string, { principals: string[]; resources: string[] }> = {
      orchestrationCommand: {
        principals: ['User'],
        // add-capability-registry task 1.7: ManualTask appended (completion).
        resources: ['ProcessFlow', 'PlanItem', 'FalloutTask', 'ManualTask'],
      },
      viewOrchestrationData: {
        principals: ['User'],
        // add-capability-registry task 1.7: ManualTask appended (reads).
        resources: ['ProcessFlow', 'PlanItem', 'FalloutTask', 'OrderStatus', 'ManualTask'],
      },
    };
    for (const [name, spec] of Object.entries(expected)) {
      const action = schema.GalaxyIdentity.actions[name];
      expect(action).toBeDefined();
      expect(action.appliesTo.principalTypes).toEqual(spec.principals);
      expect(action.appliesTo.resourceTypes).toEqual(spec.resources);
      for (const r of action.appliesTo.resourceTypes) {
        expect(schema.GalaxyIdentity.entityTypes).toHaveProperty(r);
      }
    }
  });

  test('registers GalaxyIdentity::Action manageArchetypeRegistry (User principals only, no permit here) (add-archetype-registry 7.3)', () => {
    // design › Security and IAM › Cedar reference schema: the registry
    // mutation action is registered for User principals against the
    // ArchetypeRegistryResource resource type. The permit
    // `name/serviceCatalogManageArchetypeRegistry` (serviceDesigner + admin)
    // lives in Galaxy-dev-ServiceCatalog (task 7.1) — NOT in Identity.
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
    const action = schema.GalaxyIdentity.actions.manageArchetypeRegistry;
    expect(action).toBeDefined();
    expect(action.appliesTo.principalTypes).toEqual(['User']);
    expect(action.appliesTo.resourceTypes).toEqual(['ArchetypeRegistryResource']);
    expect(schema.GalaxyIdentity.entityTypes).toHaveProperty('ArchetypeRegistryResource');
    // No permit is added in the Identity stack: the only grant for the new
    // action lives in ServiceCatalogStack (task 7.1).
    const policies = synthIdentity().findResources('AWS::VerifiedPermissions::Policy');
    const statements = Object.values(policies).map(
      (p) =>
        (p.Properties as { Definition?: { Static?: { Statement?: string } } }).Definition?.Static
          ?.Statement ?? '',
    );
    expect(statements.some((s) => s.includes('manageArchetypeRegistry'))).toBe(false);
  });

});

describe('IdentityStack — orchestration Cedar grants (add-orchestration 7.1, m-1129/TM-ORCH-01)', () => {
  function orchestrationPolicyStatement(name: string): string {
    const policies = synthIdentity().findResources('AWS::VerifiedPermissions::Policy');
    const policy = Object.values(policies).find(
      (p) => (p.Properties as { Name?: string }).Name === `name/${name}`,
    );
    expect(policy).toBeDefined();
    return (
      (policy!.Properties as { Definition?: { Static?: { Statement?: string } } }).Definition
        ?.Static?.Statement ?? ''
    );
  }

  test('orderOperations is granted orchestrationCommand (admin rides the delivered blanket)', () => {
    const statement = orchestrationPolicyStatement('orchestrationCommandAccess');
    expect(statement).toContain('orchestrationCommand');
    expect(statement).toContain('principal is User');
    expect(statement).toContain('principal.roles.contains("orderOperations")');
    // Fail closed: exactly the orderOperations role (admin via adminFullAccess).
    expect(statement).not.toContain('customerProjectManager');
    expect(statement).not.toContain('principal is Client');
  });

  test('orderOperations + internal (integrationEngineer) are granted viewOrchestrationData', () => {
    const statement = orchestrationPolicyStatement('orchestrationReadAccess');
    expect(statement).toContain('viewOrchestrationData');
    expect(statement).toContain('principal is User');
    expect(statement).toContain('principal.roles.contains("orderOperations")');
    expect(statement).toContain('principal.roles.contains("integrationEngineer")');
  });

  test('m-1129/TM-ORCH-01: NO policy grants the orchestration actions to customerProjectManager', () => {
    // Every policy in the Identity stack is scanned: the two orchestration
    // actions appear ONLY in the two role-keyed grants above (orderOperations
    // + integrationEngineer). A PM sees orchestration data only through the
    // project-management projections (row-filtered by assignment,
    // add-vertical-slice-ui) — never through the TMF701 surface.
    const policies = synthIdentity().findResources('AWS::VerifiedPermissions::Policy');
    const statements = Object.values(policies).map(
      (p) =>
        (p.Properties as { Definition?: { Static?: { Statement?: string } } }).Definition?.Static
          ?.Statement ?? '',
    );
    const orchestrationStatements = statements.filter(
      (s) => s.includes('orchestrationCommand') || s.includes('viewOrchestrationData'),
    );
    expect(orchestrationStatements).toHaveLength(2);
    for (const statement of orchestrationStatements) {
      expect(statement).not.toContain('customerProjectManager');
      expect(statement).not.toContain('principal is Client');
    }
  });

  test('board m-1143: the client-id-pinned orchestration policies are NOT in Identity (CFN cycle)', () => {
    // registerHub / publishEvent / manageServiceOrder / manageProductOrder
    // grants for the orchestration M2M client live in the
    // Galaxy-dev-Orchestration stack (the delivered service-ordering
    // precedent): Identity deploys BEFORE ComponentIdentities provisions the
    // client, so a client-id interpolation here would close a CFN cycle.
    const policies = synthIdentity().findResources('AWS::VerifiedPermissions::Policy');
    const statements = Object.values(policies).map(
      (p) =>
        (p.Properties as { Definition?: { Static?: { Statement?: string } } }).Definition?.Static
          ?.Statement ?? '',
    );
    for (const action of ['registerHub', 'publishEvent', 'manageServiceOrder', 'manageProductOrder']) {
      expect(statements.some((s) => s.includes(`"${action}"`))).toBe(false);
    }
  });
});

describe('IdentityStack — integration-hub Cedar grant (add-integration-hub 7.1, F-01)', () => {
  test('integrationEngineer is granted all four integration-hub actions', () => {
    const policies = synthIdentity().findResources('AWS::VerifiedPermissions::Policy');
    const policy = Object.values(policies).find(
      (p) => (p.Properties as { Name?: string }).Name === 'name/integrationEngineerIntegrationHubAccess',
    );
    expect(policy).toBeDefined();
    const statement =
      (policy!.Properties as { Definition?: { Static?: { Statement?: string } } }).Definition
        ?.Static?.Statement ?? '';
    for (const action of [
      'manageIntegrationSystem',
      'manageMapping',
      'viewIntegrationSystem',
      'viewMapping',
    ]) {
      expect(statement).toContain(`GalaxyIdentity::Action::"${action}"`);
    }
    expect(statement).toContain('principal.roles.contains("integrationEngineer")');
    // ICA-08 principal-type guard (a Client principal must not error on roles).
    expect(statement).toContain('principal is User');
  });

  test('F-01: no policy grants the integration-hub read actions to customerProjectManager', () => {
    const policies = synthIdentity().findResources('AWS::VerifiedPermissions::Policy');
    for (const policy of Object.values(policies)) {
      const statement =
        (policy!.Properties as { Definition?: { Static?: { Statement?: string } } }).Definition
          ?.Static?.Statement ?? '';
      if (statement.includes('customerProjectManager')) {
        // The delivered PM policies may only touch the demo actions — never an
        // integration-hub action (the registry is internal platform config).
        expect(statement).not.toContain('viewIntegrationSystem');
        expect(statement).not.toContain('viewMapping');
        expect(statement).not.toContain('manageIntegrationSystem');
        expect(statement).not.toContain('manageMapping');
      }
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

describe('IdentityStack — entity-audit-trail Cedar grant (add-entity-audit-trail 7.1)', () => {
  /** All Cedar policy statements in the stack, keyed by VP policy name. */
  function policyStatements(): Record<string, string> {
    const policies = synthIdentity().findResources('AWS::VerifiedPermissions::Policy');
    const out: Record<string, string> = {};
    for (const policy of Object.values(policies)) {
      const name = (policy.Properties as { Name?: string }).Name ?? '';
      out[name] =
        (policy.Properties as { Definition?: { Static?: { Statement?: string } } }).Definition
          ?.Static?.Statement ?? '';
    }
    return out;
  }

  test('registers GalaxyIdentity::Action viewProductOrderData (User + Client, ProductOrderAudit)', () => {
    // design › Security and IAM (m-1555 item 1 / m-1662): the action gates
    // ONLY the new GET /auditRecord history read. The schema registers BOTH
    // principal kinds (the delivered TM-SC-5 pattern), but the ONLY permit is
    // the role-keyed User one below — a Client principal gets implicit deny.
    const schemas = synthIdentity().findResources('AWS::VerifiedPermissions::PolicyStore');
    const store = Object.values(schemas)[0].Properties as { Schema?: { CedarJson?: string } };
    const schema = JSON.parse(store.Schema?.CedarJson ?? '{}') as {
      GalaxyIdentity: {
        actions: Record<string, { appliesTo: { principalTypes: string[]; resourceTypes: string[] } }>;
        entityTypes: Record<string, unknown>;
      };
    };
    const action = schema.GalaxyIdentity.actions.viewProductOrderData;
    expect(action).toBeDefined();
    expect(action.appliesTo.principalTypes).toEqual(['User', 'Client']);
    expect(action.appliesTo.resourceTypes).toEqual(['ProductOrderAudit']);
    // The resource type is a registered entity type (the reference schema is
    // self-consistent; the backend passes resource="ProductOrderAudit").
    expect(schema.GalaxyIdentity.entityTypes).toHaveProperty('ProductOrderAudit');
  });

  test('orderOperations + integrationEngineer are granted viewProductOrderData (admin rides the blanket)', () => {
    const statement = policyStatements()['name/productOrderAuditReadAccess'];
    expect(statement).toBeDefined();
    expect(statement).toContain('GalaxyIdentity::Action::"viewProductOrderData"');
    expect(statement).toContain('principal is User');
    expect(statement).toContain('principal.roles.contains("orderOperations")');
    expect(statement).toContain('principal.roles.contains("integrationEngineer")');
    // customerProjectManager is DELIBERATELY ABSENT (the audit history is an
    // internal read surface; PMs see customer-scoped data through the
    // project-management projections, ICA-09).
    expect(statement).not.toContain('customerProjectManager');
  });

  test('NO M2M grant: the only policy mentioning viewProductOrderData is the role-keyed User permit', () => {
    // design › Security and IAM: M2M clients are NOT granted the action (no
    // M2M audit-read consumer exists). Scanning EVERY policy in the stack:
    // exactly one mentions the action, it is the role-keyed permit, and it
    // carries the ICA-08 `principal is User` guard (a Client principal can
    // never traverse it — implicit deny → 403, fail closed).
    const statements = policyStatements();
    const mentioning = Object.entries(statements).filter(([, s]) =>
      s.includes('viewProductOrderData'),
    );
    expect(mentioning).toHaveLength(1);
    const [name, statement] = mentioning[0];
    expect(name).toBe('name/productOrderAuditReadAccess');
    expect(statement).toContain('principal is User');
    expect(statement).not.toContain('principal is Client');
  });

  test('order retrieval stays auth-only: no existing permit was touched (additive-only)', () => {
    // The delivered manageProductOrder grant (the orderIntakeProductOrder
    // policy in the ProductOrdering stack pins the CPQ client) is untouched:
    // no Identity-stack policy mentions manageProductOrder, and the only
    // NEW policy in this change is productOrderAuditReadAccess.
    const statements = policyStatements();
    for (const [, statement] of Object.entries(statements)) {
      expect(statement).not.toContain('manageProductOrder');
    }
    expect(Object.keys(statements)).toContain('name/productOrderAuditReadAccess');
  });

  test('registers the four installed-base / adoption actions (add-installed-base-read-and-adopt 7.1)', () => {
    // design › Security and IAM: readInstalledBase (User + Client — the
    // product-ordering M2M client is pinned by the InventorySync stack's
    // named-Client permit), submitAdoptionBatch (User + Client apply, but the
    // seeded policy pins only the order-operations role), manageAdoptionBatch
    // + viewAdoptionBatch (User-only — system clients deliberately excluded).
    // The resource types match the delivered service's authorize() resource=
    // strings (installed_base.py / adoption.py).
    const schemas = synthIdentity().findResources('AWS::VerifiedPermissions::PolicyStore');
    const store = Object.values(schemas)[0].Properties as { Schema?: { CedarJson?: string } };
    const schema = JSON.parse(store.Schema?.CedarJson ?? '{}') as {
      GalaxyIdentity: {
        actions: Record<string, { appliesTo: { principalTypes: string[]; resourceTypes: string[] } }>;
        entityTypes: Record<string, unknown>;
      };
    };
    const expected: Array<[string, string[], string[]]> = [
      ['readInstalledBase', ['User', 'Client'], ['InstalledBase']],
      ['submitAdoptionBatch', ['User', 'Client'], ['AdoptionBatch']],
      ['manageAdoptionBatch', ['User'], ['AdoptionBatch']],
      ['viewAdoptionBatch', ['User'], ['AdoptionBatch', 'AdoptionEntry']],
    ];
    for (const [name, principalTypes, resourceTypes] of expected) {
      const action = schema.GalaxyIdentity.actions[name];
      expect(action).toBeDefined();
      expect(action.appliesTo.principalTypes).toEqual(principalTypes);
      expect(action.appliesTo.resourceTypes).toEqual(resourceTypes);
      for (const r of resourceTypes) {
        expect(schema.GalaxyIdentity.entityTypes).toHaveProperty(r);
      }
    }
  });

  test('registers the pm-assignment Cedar schema (add-pm-assignment-and-checklists 11.2, design › Security and IAM › Cedar)', () => {
    // The single ownership-sensitive action (ADR-0024 decision 4) applies to
    // User principals only (an M2M client never assigns). Resource types:
    // ProjectRecord (owning PM / supervising PGM), ProjectAssignmentRule (TM-3
    // scoped PGM rule maintenance + unscoped rule read), ProjectChecklistTemplate
    // (admin + PGM template maintenance) and UnassignedQueue (the shared claim
    // pool — the handler picks UnassignedQueue for an unassigned project, where
    // claim/first-assign authorize with manageProjectAssignment). Reference
    // schema only (validation OFF); every resource type is a declared entity
    // type.
    const schemas = synthIdentity().findResources('AWS::VerifiedPermissions::PolicyStore');
    const store = Object.values(schemas)[0].Properties as { Schema?: { CedarJson?: string } };
    const schema = JSON.parse(store.Schema?.CedarJson ?? '{}') as {
      GalaxyIdentity: {
        actions: Record<string, { appliesTo: { principalTypes: string[]; resourceTypes: string[] } }>;
        entityTypes: Record<string, { shape?: { attributes?: Record<string, unknown> } }>;
      };
    };
    const action = schema.GalaxyIdentity.actions.manageProjectAssignment;
    expect(action).toBeDefined();
    expect(action.appliesTo.principalTypes).toEqual(['User']);
    // assign-projects-through-user-groups (task 6.1; design › Security and
    // IAM › Cedar reference schema): manageProjectAssignment also applies to
    // GroupQueue (the group-owned row claim/assign decision) and GroupTarget
    // (the any-row group-target decision; no permit beyond adminFullAccess),
    // appended after UnassignedQueue keeping the delivered order.
    expect(action.appliesTo.resourceTypes).toEqual([
      'ProjectRecord',
      'ProjectAssignmentRule',
      'ProjectChecklistTemplate',
      'UnassignedQueue',
      'GroupQueue',
      'GroupTarget',
    ]);
    for (const r of action.appliesTo.resourceTypes) {
      expect(schema.GalaxyIdentity.entityTypes).toHaveProperty(r);
    }
    // the User entity declares roles + sub: the owning-PM leg of the
    // ProjectRecord permit reads `principal.sub` (the caller subject).
    const userAttributes = schema.GalaxyIdentity.entityTypes.User.shape?.attributes ?? {};
    expect(userAttributes).toHaveProperty('roles');
    expect(userAttributes).toHaveProperty('sub');
  });

  test('registers the MyFollowUps resource type for readProjectData (add-pm-assignment-and-checklists 11.8, m-3426 (b))', () => {
    // design › Security and IAM › Cedar — Own follow-ups (MyFollowUps
    // resource type); m-3426 (b) / decision m-3527: the role-free
    // own-follow-ups permit authorizes readProjectData on MyFollowUps, so the
    // reference schema declares MyFollowUps as an entity type and lists it in
    // readProjectData.appliesTo.resourceTypes. Reference-only (validation OFF).
    const schemas = synthIdentity().findResources('AWS::VerifiedPermissions::PolicyStore');
    const store = Object.values(schemas)[0].Properties as { Schema?: { CedarJson?: string } };
    const schema = JSON.parse(store.Schema?.CedarJson ?? '{}') as {
      GalaxyIdentity: {
        actions: Record<string, { appliesTo: { principalTypes: string[]; resourceTypes: string[] } }>;
        entityTypes: Record<string, unknown>;
      };
    };
    const action = schema.GalaxyIdentity.actions.readProjectData;
    expect(action).toBeDefined();
    expect(action.appliesTo.resourceTypes).toContain('MyFollowUps');
    expect(schema.GalaxyIdentity.entityTypes).toHaveProperty('MyFollowUps');
    // The existing principalTypes pair is unchanged.
    expect(action.appliesTo.principalTypes).toEqual(['User', 'Client']);
  });
});

describe('IdentityStack — capability-routing Cedar schema and grants (add-capability-registry 1.7, threat-model V-2)', () => {
  function cedarSchema(): {
    GalaxyIdentity: {
      actions: Record<string, { appliesTo: { principalTypes: string[]; resourceTypes: string[] } }>;
      entityTypes: Record<string, unknown>;
    };
  } {
    const schemas = synthIdentity().findResources('AWS::VerifiedPermissions::PolicyStore');
    const store = Object.values(schemas)[0].Properties as { Schema?: { CedarJson?: string } };
    return JSON.parse(store.Schema?.CedarJson ?? '{}');
  }

  function policyStatements(): Record<string, string> {
    const policies = synthIdentity().findResources('AWS::VerifiedPermissions::Policy');
    const out: Record<string, string> = {};
    for (const policy of Object.values(policies)) {
      const name = (policy.Properties as { Name?: string }).Name ?? '';
      out[name] =
        (policy.Properties as { Definition?: { Static?: { Statement?: string } } }).Definition
          ?.Static?.Statement ?? '';
    }
    return out;
  }

  test('registers the three capability-routing actions and the four entity types (design §10.3)', () => {
    // design › §10.3 / D8: manageCapabilityRouting + viewCapabilityRouting are
    // User-only; resolveCapability applies to [User, Client] (users via the
    // role policy, orchestration's M2M client via the IntegrationHub stack's
    // named-Client policy). User entity types: Capability, CapabilityAdapter,
    // CapabilityRoute, ManualTask.
    const schema = cedarSchema();
    const expected: Record<string, { principals: string[]; resources: string[] }> = {
      manageCapabilityRouting: {
        principals: ['User'],
        resources: ['Capability', 'CapabilityAdapter', 'CapabilityRoute'],
      },
      viewCapabilityRouting: {
        principals: ['User'],
        resources: ['Capability', 'CapabilityAdapter', 'CapabilityRoute'],
      },
      resolveCapability: {
        principals: ['User', 'Client'],
        resources: ['Capability'],
      },
    };
    for (const [name, spec] of Object.entries(expected)) {
      const action = schema.GalaxyIdentity.actions[name];
      expect(action).toBeDefined();
      expect(action.appliesTo.principalTypes).toEqual(spec.principals);
      expect(action.appliesTo.resourceTypes).toEqual(spec.resources);
      for (const r of action.appliesTo.resourceTypes) {
        expect(schema.GalaxyIdentity.entityTypes).toHaveProperty(r);
      }
    }
    for (const entity of ['Capability', 'CapabilityAdapter', 'CapabilityRoute', 'ManualTask']) {
      expect(schema.GalaxyIdentity.entityTypes).toHaveProperty(entity);
    }
  });

  test('the two integrationEngineer capability-routing policy texts match design §10.2 exactly', () => {
    // design › §10.2 exact texts. admin rides the delivered adminFullAccess
    // blanket; customerProjectManager holds neither (implicit deny → 403).
    const statements = policyStatements();
    const manage = statements['name/capabilityRoutingManage'];
    expect(manage).toBe(
      'permit(principal, action == GalaxyIdentity::Action::"manageCapabilityRouting", resource)\n' +
        '  when { principal is User && principal.roles.contains("integrationEngineer") };',
    );
    const read = statements['name/capabilityRoutingRead'];
    expect(read).toBe(
      'permit(principal, action in [\n' +
        '    GalaxyIdentity::Action::"viewCapabilityRouting",\n' +
        '    GalaxyIdentity::Action::"resolveCapability"\n' +
        '  ], resource)\n' +
        '  when { principal is User && principal.roles.contains("integrationEngineer") };',
    );
    expect(manage).not.toContain('customerProjectManager');
    expect(read).not.toContain('customerProjectManager');
    expect(manage).not.toContain('principal is Client');
    expect(read).not.toContain('principal is Client');
  });

  test('delivered Cedar policy texts are unchanged (additive-only)', () => {
    // The ten delivered policy statements must stay byte-identical; only the
    // two capabilityRouting* policies are added by add-capability-registry.
    const statements = policyStatements();
    const delivered: Record<string, string> = {
      adminFullAccess:
        'permit(principal, action, resource) when { principal is User && ' +
        'principal.roles.contains("admin") };',
      pmReadDemoCollection:
        'permit(principal, action == GalaxyIdentity::Action::"readDemoCollection", resource) ' +
        'when { principal is User && principal.roles.contains("customerProjectManager") };',
      pmReadAssignedDemoRecord:
        'permit(principal, action == GalaxyIdentity::Action::"readDemoRecord", resource) ' +
        'when { principal is User && principal.roles.contains("customerProjectManager") ' +
        '&& context.assignedCustomers.contains(context.targetCustomer) };',
      m2mReadDemoCollection:
        'permit(principal is Client, action == GalaxyIdentity::Action::"readDemoCollection", resource);',
      integrationEngineerIntegrationHubAccess:
        'permit(principal, action in [\n' +
        '    GalaxyIdentity::Action::"manageIntegrationSystem",\n' +
        '    GalaxyIdentity::Action::"manageMapping",\n' +
        '    GalaxyIdentity::Action::"viewIntegrationSystem",\n' +
        '    GalaxyIdentity::Action::"viewMapping"\n' +
        '  ], resource)\n' +
        '  when { principal is User && principal.roles.contains("integrationEngineer") };',
      modelRegistryRead:
        'permit(principal, action == GalaxyIdentity::Action::"readModelRegistry", resource);',
      orchestrationCommandAccess:
        'permit(principal, action == GalaxyIdentity::Action::"orchestrationCommand", resource) ' +
        'when { principal is User && principal.roles.contains("orderOperations") };',
      orchestrationReadAccess:
        'permit(principal, action == GalaxyIdentity::Action::"viewOrchestrationData", resource) ' +
        'when { principal is User && (principal.roles.contains("orderOperations") ' +
        '|| principal.roles.contains("integrationEngineer")) };',
      operateNotificationsAccess:
        'permit(principal, action == GalaxyIdentity::Action::"operateNotifications", resource) ' +
        'when { principal is User && principal.roles.contains("orderOperations") };',
      productOrderAuditReadAccess:
        'permit(principal, action == GalaxyIdentity::Action::"viewProductOrderData", resource) ' +
        'when { principal is User && (principal.roles.contains("orderOperations") ' +
        '|| principal.roles.contains("integrationEngineer")) };',
    };
    for (const [name, text] of Object.entries(delivered)) {
      expect(statements[`name/${name}`]).toBe(text);
    }
    // Beyond the delivered ten: the new pair plus the committed-date grant, the
    // five additive order-read permits (scope-order-reads-to-assigned-customers
    // 5.1) and the five additive user-group permits (add-user-groups 5.1).
    const names = Object.keys(statements).sort();
    expect(names).toEqual(
      [
        'adminFullAccess',
        'pmReadDemoCollection',
        'pmReadAssignedDemoRecord',
        'm2mReadDemoCollection',
        'integrationEngineerIntegrationHubAccess',
        'capabilityRoutingManage',
        'capabilityRoutingRead',
        'modelRegistryRead',
        'orchestrationCommandAccess',
        'orchestrationReadAccess',
        'operateNotificationsAccess',
        'productOrderAuditReadAccess',
        'setProductOrderCommitmentDateAccess',
        'orderReadUnrestricted',
        'orderReadScopedCollections',
        'orderReadScopedProductOrderRecord',
        'orderReadScopedServiceOrderRecord',
        'orderReadClient',
        'groupAdminManageMembership',
        'groupAdminReadUserGroupCollection',
        'groupAdminReadUserGroup',
        'groupAdminSearchDirectoryUsers',
        'userGroupAuthorityRead',
      ]
        .map((n) => `name/${n}`)
        .sort(),
    );
  });
});


describe('IdentityStack — committed-date Cedar grant (add-four-date-model 5.1, ADR-0041)', () => {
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

  function policyStatements(): Record<string, string> {
    const policies = synthIdentity().findResources('AWS::VerifiedPermissions::Policy');
    const out: Record<string, string> = {};
    for (const policy of Object.values(policies)) {
      const name = (policy.Properties as { Name?: string }).Name ?? '';
      out[name] =
        (policy.Properties as { Definition?: { Static?: { Statement?: string } } }).Definition
          ?.Static?.Statement ?? '';
    }
    return out;
  }

  test('registers GalaxyIdentity::Action setProductOrderCommitmentDate (User / ProductOrder)', () => {
    // ADR-0041: the dedicated least-privilege action on resource ProductOrder,
    // User principals only (no Client principal is granted it).
    const schema = cedarSchema();
    const action = schema.GalaxyIdentity.actions.setProductOrderCommitmentDate;
    expect(action).toBeDefined();
    expect(action.appliesTo.principalTypes).toEqual(['User']);
    expect(action.appliesTo.resourceTypes).toEqual(['ProductOrder']);
    expect(schema.GalaxyIdentity.entityTypes).toHaveProperty('ProductOrder');
  });

  test('orderOperations is granted setProductOrderCommitmentDate (admin rides the delivered blanket)', () => {
    const statement = policyStatements()['name/setProductOrderCommitmentDateAccess'];
    expect(statement).toBeDefined();
    expect(statement).toContain('GalaxyIdentity::Action::"setProductOrderCommitmentDate"');
    expect(statement).toContain('principal is User');
    expect(statement).toContain('principal.roles.contains("orderOperations")');
    // Fail closed: no other role and no M2M principal traverses the permit.
    expect(statement).not.toContain('customerProjectManager');
    expect(statement).not.toContain('integrationEngineer');
    expect(statement).not.toContain('principal is Client');
  });

  test('admin is covered by the delivered adminFullAccess blanket, not a dedicated permit', () => {
    const statements = policyStatements();
    const blanket = statements['name/adminFullAccess'];
    expect(blanket).toBe(
      'permit(principal, action, resource) when { principal is User && ' +
        'principal.roles.contains("admin") };',
    );
    // Exactly one policy mentions the action: the orderOperations permit.
    const mentioning = Object.entries(statements).filter(([, s]) =>
      s.includes('setProductOrderCommitmentDate'),
    );
    expect(mentioning).toHaveLength(1);
    expect(mentioning[0][0]).toBe('name/setProductOrderCommitmentDateAccess');
  });

  test('no other role holds setProductOrderCommitmentDate', () => {
    // Every policy mentioning the action names only the orderOperations role.
    const statements = policyStatements();
    const granting = Object.entries(statements).filter(([, s]) =>
      s.includes('setProductOrderCommitmentDate'),
    );
    expect(granting.length).toBeGreaterThan(0);
    for (const [, statement] of granting) {
      const roles = [...statement.matchAll(/principal\.roles\.contains\("([^"]+)"\)/g)].map(
        (m) => m[1],
      );
      expect(roles).toEqual(['orderOperations']);
    }
  });
});

describe('IdentityStack — hierarchy Cedar schema (add-project-hierarchy-model 7.1)', () => {
  test('registers GalaxyIdentity::Action manageRolloutGroup, manageRelease and readProjectReleaseView', () => {
    // design › Security and IAM; threat-model S2/I1/I3/E2: the three
    // release-driven-hierarchy actions. manageRolloutGroup (group
    // create/rename/assignManager/assignSite/removeSite) and manageRelease
    // (release create/addSite/removeSite/release) are customer-scoped command
    // actions — User principals ONLY (a customerProjectManager assigned to the
    // project's customer, via the ProjectManagement stack's role-keyed permits;
    // admin rides the delivered adminFullAccess blanket; a Client is denied).
    // readProjectReleaseView is the internal M2M releaseView read — Client
    // principals ONLY, bound to sourceComponent == "product-ordering" by the
    // additive ProjectManagement-stack permit (never part of the PM user REST
    // surface). The resource types match the hierarchy decision resources.
    const schemas = synthIdentity().findResources('AWS::VerifiedPermissions::PolicyStore');
    const store = Object.values(schemas)[0].Properties as { Schema?: { CedarJson?: string } };
    const schema = JSON.parse(store.Schema?.CedarJson ?? '{}') as {
      GalaxyIdentity: {
        actions: Record<string, { appliesTo: { principalTypes: string[]; resourceTypes: string[] } }>;
        entityTypes: Record<string, unknown>;
      };
    };
    const expected: Array<[string, string[], string[]]> = [
      ['manageRolloutGroup', ['User'], ['RolloutGroup']],
      ['manageRelease', ['User'], ['Release']],
      ['readProjectReleaseView', ['Client'], ['ProjectReleaseView']],
    ];
    for (const [name, principalTypes, resourceTypes] of expected) {
      const action = schema.GalaxyIdentity.actions[name];
      expect(action).toBeDefined();
      expect(action.appliesTo.principalTypes).toEqual(principalTypes);
      expect(action.appliesTo.resourceTypes).toEqual(resourceTypes);
      for (const r of resourceTypes) {
        expect(schema.GalaxyIdentity.entityTypes).toHaveProperty(r);
      }
    }
    // The schema action list carries the three new actions alongside the
    // delivered ones (48 delivered + 3, plus one from
    // add-pm-assignment-and-checklists = 52; plus the two order-read actions
    // from scope-order-reads-to-assigned-customers 5.1 = 54; plus the five
    // user-group actions from add-user-groups 5.1 = 59; plus readAssignmentTarget
    // from assign-projects-through-user-groups 6.1 = 60).
    const actionNames = Object.keys(schema.GalaxyIdentity.actions);
    expect(actionNames).toHaveLength(60);
    for (const [name] of expected) {
      expect(actionNames).toContain(name);
    }
  });
});

describe('IdentityStack — order-read Cedar schema and five additive permits (scope-order-reads-to-assigned-customers 5.1, ADR-0050)', () => {
  function cedarSchema(): {
    GalaxyIdentity: {
      actions: Record<string, { appliesTo: { principalTypes: string[]; resourceTypes: string[] } }>;
      entityTypes: Record<string, unknown>;
    };
  } {
    const schemas = synthIdentity().findResources('AWS::VerifiedPermissions::PolicyStore');
    const store = Object.values(schemas)[0].Properties as { Schema?: { CedarJson?: string } };
    return JSON.parse(store.Schema?.CedarJson ?? '{}');
  }

  function policyStatements(): Record<string, string> {
    const policies = synthIdentity().findResources('AWS::VerifiedPermissions::Policy');
    const out: Record<string, string> = {};
    for (const policy of Object.values(policies)) {
      const name = (policy.Properties as { Name?: string }).Name ?? '';
      out[name] =
        (policy.Properties as { Definition?: { Static?: { Statement?: string } } }).Definition
          ?.Static?.Statement ?? '';
    }
    return out;
  }

  test('registers readProductOrderData and readServiceOrderData actions and the three entity types', () => {
    // design › Security and IAM › Cedar schema: both actions apply to User and
    // Client principals; the three new resource types are declared entity types
    // (ProductOrder and ServiceOrder already exist).
    const schema = cedarSchema();
    const expected: Record<string, { principals: string[]; resources: string[] }> = {
      readProductOrderData: {
        principals: ['User', 'Client'],
        resources: ['ProductOrderCollection', 'ProductOrder'],
      },
      readServiceOrderData: {
        principals: ['User', 'Client'],
        resources: ['ServiceOrderCollection', 'ServiceOrder', 'ServiceOrderDecomposition'],
      },
    };
    for (const [name, spec] of Object.entries(expected)) {
      const action = schema.GalaxyIdentity.actions[name];
      expect(action).toBeDefined();
      expect(action.appliesTo.principalTypes).toEqual(spec.principals);
      expect(action.appliesTo.resourceTypes).toEqual(spec.resources);
      for (const r of spec.resources) {
        expect(schema.GalaxyIdentity.entityTypes).toHaveProperty(r);
      }
    }
    for (const entity of ['ProductOrderCollection', 'ServiceOrderCollection', 'ServiceOrderDecomposition']) {
      expect(schema.GalaxyIdentity.entityTypes).toHaveProperty(entity);
    }
  });

  test('the five order-read permits match the design statement texts byte-identically', () => {
    const statements = policyStatements();
    const expected: Record<string, string> = {
      orderReadUnrestricted:
        'permit(principal, action in [\n' +
        '    GalaxyIdentity::Action::"readProductOrderData",\n' +
        '    GalaxyIdentity::Action::"readServiceOrderData"\n' +
        '  ], resource)\n' +
        '  when { principal is User && (principal.roles.contains("admin") ' +
        '|| principal.roles.contains("orderOperations") ' +
        '|| principal.roles.contains("integrationEngineer") ' +
        '|| principal.roles.contains("internalReadOnly") ' +
        '|| (!principal.roles.contains("customerProjectManager") ' +
        '&& !principal.roles.contains("programManager"))) };',
      orderReadScopedCollections:
        'permit(principal, action in [\n' +
        '    GalaxyIdentity::Action::"readProductOrderData",\n' +
        '    GalaxyIdentity::Action::"readServiceOrderData"\n' +
        '  ], resource)\n' +
        '  when { principal is User ' +
        '&& (resource is ProductOrderCollection || resource is ServiceOrderCollection) ' +
        '&& (principal.roles.contains("customerProjectManager") ' +
        '|| principal.roles.contains("programManager")) ' +
        '&& !principal.roles.contains("admin") ' +
        '&& !principal.roles.contains("orderOperations") ' +
        '&& !principal.roles.contains("integrationEngineer") ' +
        '&& !principal.roles.contains("internalReadOnly") };',
      orderReadScopedProductOrderRecord:
        'permit(principal, action == GalaxyIdentity::Action::"readProductOrderData", resource)\n' +
        '  when { principal is User && resource is ProductOrder ' +
        '&& (principal.roles.contains("customerProjectManager") ' +
        '|| principal.roles.contains("programManager")) ' +
        '&& !principal.roles.contains("admin") ' +
        '&& !principal.roles.contains("orderOperations") ' +
        '&& !principal.roles.contains("integrationEngineer") ' +
        '&& !principal.roles.contains("internalReadOnly") ' +
        '&& context has targetCustomers ' +
        '&& context.assignedCustomers.containsAny(context.targetCustomers) };',
      orderReadScopedServiceOrderRecord:
        'permit(principal, action == GalaxyIdentity::Action::"readServiceOrderData", resource)\n' +
        '  when { principal is User ' +
        '&& (resource is ServiceOrder || resource is ServiceOrderDecomposition) ' +
        '&& (principal.roles.contains("customerProjectManager") ' +
        '|| principal.roles.contains("programManager")) ' +
        '&& !principal.roles.contains("admin") ' +
        '&& !principal.roles.contains("orderOperations") ' +
        '&& !principal.roles.contains("integrationEngineer") ' +
        '&& !principal.roles.contains("internalReadOnly") ' +
        '&& context has targetCustomers ' +
        '&& context.assignedCustomers.containsAny(context.targetCustomers) };',
      orderReadClient:
        'permit(principal is Client, action in [\n' +
        '    GalaxyIdentity::Action::"readProductOrderData",\n' +
        '    GalaxyIdentity::Action::"readServiceOrderData"\n' +
        '  ], resource);',
    };
    for (const [name, text] of Object.entries(expected)) {
      expect(statements[`name/${name}`]).toBe(text);
    }
  });

  test('the four role-keyed permits guard principal is User; orderReadClient is the only Client permit', () => {
    const statements = policyStatements();
    for (const name of [
      'orderReadUnrestricted',
      'orderReadScopedCollections',
      'orderReadScopedProductOrderRecord',
      'orderReadScopedServiceOrderRecord',
    ]) {
      const statement = statements[`name/${name}`];
      expect(statement).toContain('principal is User');
      expect(statement).not.toContain('principal is Client');
    }
    const clientStatement = statements['name/orderReadClient'];
    expect(clientStatement).toContain('principal is Client');
    expect(clientStatement).not.toContain('principal is User');
    expect(clientStatement).not.toContain('principal.roles.contains');
  });

  test('the three scoped permits negate all four unrestricted roles', () => {
    // T-7: mixed-role precedence — a holder of a scoped role plus any
    // unrestricted role misses every scoped permit and uses orderReadUnrestricted.
    const statements = policyStatements();
    for (const name of [
      'orderReadScopedCollections',
      'orderReadScopedProductOrderRecord',
      'orderReadScopedServiceOrderRecord',
    ]) {
      const statement = statements[`name/${name}`];
      for (const role of ['admin', 'orderOperations', 'integrationEngineer', 'internalReadOnly']) {
        expect(statement).toContain(`!principal.roles.contains("${role}")`);
      }
      expect(statement).toContain('principal.roles.contains("customerProjectManager")');
      expect(statement).toContain('principal.roles.contains("programManager")');
    }
  });

  test('the two record permits require targetCustomers and containsAny', () => {
    const statements = policyStatements();
    for (const name of [
      'orderReadScopedProductOrderRecord',
      'orderReadScopedServiceOrderRecord',
    ]) {
      const statement = statements[`name/${name}`];
      expect(statement).toContain('context has targetCustomers');
      expect(statement).toContain('context.assignedCustomers.containsAny(context.targetCustomers)');
    }
    // The unrestricted and collection permits carry no target condition.
    for (const name of ['orderReadUnrestricted', 'orderReadScopedCollections']) {
      expect(statements[`name/${name}`]).not.toContain('targetCustomers');
    }
  });

  test('productOrderAuditReadAccess and adminFullAccess remain byte-identical', () => {
    const statements = policyStatements();
    expect(statements['name/productOrderAuditReadAccess']).toBe(
      'permit(principal, action == GalaxyIdentity::Action::"viewProductOrderData", resource) ' +
        'when { principal is User && (principal.roles.contains("orderOperations") ' +
        '|| principal.roles.contains("integrationEngineer")) };',
    );
    expect(statements['name/adminFullAccess']).toBe(
      'permit(principal, action, resource) when { principal is User && ' +
        'principal.roles.contains("admin") };',
    );
  });
});

describe('IdentityStack — user-group Cedar actions and policies (add-user-groups 5.1)', () => {
  function cedarSchema(): {
    GalaxyIdentity: {
      actions: Record<string, { appliesTo: { principalTypes: string[]; resourceTypes: string[] } }>;
      entityTypes: Record<string, unknown>;
    };
  } {
    const schemas = synthIdentity().findResources('AWS::VerifiedPermissions::PolicyStore');
    const store = Object.values(schemas)[0].Properties as { Schema?: { CedarJson?: string } };
    return JSON.parse(store.Schema?.CedarJson ?? '{}');
  }

  function policyStatements(): Record<string, string> {
    const policies = synthIdentity().findResources('AWS::VerifiedPermissions::Policy');
    const out: Record<string, string> = {};
    for (const policy of Object.values(policies)) {
      const name = (policy.Properties as { Name?: string }).Name ?? '';
      out[name] =
        (policy.Properties as { Definition?: { Static?: { Statement?: string } } }).Definition
          ?.Static?.Statement ?? '';
    }
    return out;
  }

  test('registers the five user-group actions (User principals only, design › Security and IAM)', () => {
    // design › Security and IAM › Cedar schema and policies (Q5): every new
    // action applies to User principals only — a Client (M2M) token holds no
    // permit for any new group action (implicit deny → 403, fail closed).
    const schema = cedarSchema();
    const expected: Record<string, { principals: string[]; resources: string[] }> = {
      manageUserGroup: { principals: ['User'], resources: ['UserGroup'] },
      manageGroupMembership: { principals: ['User'], resources: ['UserGroupMember'] },
      readUserGroup: { principals: ['User'], resources: ['UserGroup', 'UserGroupCollection'] },
      searchDirectoryUsers: { principals: ['User'], resources: ['UserDirectory'] },
      readUserGroupAuthority: { principals: ['User'], resources: ['UserGroupAuthority'] },
    };
    for (const [name, spec] of Object.entries(expected)) {
      const action = schema.GalaxyIdentity.actions[name];
      expect(action).toBeDefined();
      expect(action.appliesTo.principalTypes).toEqual(spec.principals);
      expect(action.appliesTo.resourceTypes).toEqual(spec.resources);
      for (const r of spec.resources) {
        expect(schema.GalaxyIdentity.entityTypes).toHaveProperty(r);
      }
    }
  });

  test('the five user-group entity types are empty attribute records (reference-only)', () => {
    // design › Security and IAM: the five new entity types are empty attribute
    // records, reference-only like the delivered decision resources.
    const schema = cedarSchema();
    for (const entity of [
      'UserGroup',
      'UserGroupCollection',
      'UserGroupMember',
      'UserDirectory',
      'UserGroupAuthority',
    ]) {
      const declaration = schema.GalaxyIdentity.entityTypes[entity] as
        | { shape?: { type?: string; attributes?: Record<string, unknown> } }
        | undefined;
      expect(declaration).toBeDefined();
      expect(declaration?.shape?.type).toBe('Record');
      expect(Object.keys(declaration?.shape?.attributes ?? {})).toHaveLength(0);
    }
  });

  test('the five user-group permits match the design statement texts byte-identically', () => {
    // design › Security and IAM › Cedar schema and policies: exact statements.
    // `manageUserGroup` has NO explicit permit (admin passes the unchanged
    // adminFullAccess blanket; a non-admin or client gets implicit deny).
    const statements = policyStatements();
    const expected: Record<string, string> = {
      groupAdminManageMembership:
        'permit(principal is User, action == GalaxyIdentity::Action::"manageGroupMembership", resource)\n' +
        '  when { context has targetGroup && context has administeredGroups &&\n' +
        '         context.administeredGroups.contains(context.targetGroup) };',
      groupAdminReadUserGroupCollection:
        'permit(principal is User, action == GalaxyIdentity::Action::"readUserGroup", resource)\n' +
        '  when { resource is UserGroupCollection && context has administeredGroups &&\n' +
        '         !context.administeredGroups.isEmpty() };',
      groupAdminReadUserGroup:
        'permit(principal is User, action == GalaxyIdentity::Action::"readUserGroup", resource)\n' +
        '  when { resource is UserGroup && context has targetGroup && context has administeredGroups &&\n' +
        '         context.administeredGroups.contains(context.targetGroup) };',
      groupAdminSearchDirectoryUsers:
        'permit(principal is User, action == GalaxyIdentity::Action::"searchDirectoryUsers", resource)\n' +
        '  when { resource is UserDirectory && context has administeredGroups &&\n' +
        '         !context.administeredGroups.isEmpty() };',
      userGroupAuthorityRead:
        'permit(principal is User, action == GalaxyIdentity::Action::"readUserGroupAuthority", resource);',
    };
    for (const [name, text] of Object.entries(expected)) {
      expect(statements[`name/${name}`]).toBe(text);
    }
  });

  test('the five new permits guard principal is User and never mention principal.roles or Client', () => {
    // design › Security and IAM: every new permit carries the ICA-08
    // `principal is User` guard; none mentions `principal.roles` (so the
    // role-keyed count stays 15) and no Client permit is added (threat-model
    // S-2/E-7: an M2M token has no permit for any new group action).
    const statements = policyStatements();
    for (const name of [
      'groupAdminManageMembership',
      'groupAdminReadUserGroupCollection',
      'groupAdminReadUserGroup',
      'groupAdminSearchDirectoryUsers',
      'userGroupAuthorityRead',
    ]) {
      const statement = statements[`name/${name}`];
      expect(statement).toContain('principal is User');
      expect(statement).not.toContain('principal.roles');
      expect(statement).not.toContain('Client');
    }
    // No explicit permit for manageUserGroup: platform admin passes only via
    // the unchanged adminFullAccess blanket; no policy mentions the action.
    for (const [, statement] of Object.entries(statements)) {
      expect(statement).not.toContain('manageUserGroup');
    }
  });
});

describe('IdentityStack — group-assignment Cedar reference schema (assign-projects-through-user-groups 6.1)', () => {
  function cedarSchema(): {
    GalaxyIdentity: {
      actions: Record<string, { appliesTo: { principalTypes: string[]; resourceTypes: string[] } }>;
      entityTypes: Record<string, { shape?: { type?: string; attributes?: Record<string, unknown> } }>;
    };
  } {
    const schemas = synthIdentity().findResources('AWS::VerifiedPermissions::PolicyStore');
    const store = Object.values(schemas)[0].Properties as { Schema?: { CedarJson?: string } };
    return JSON.parse(store.Schema?.CedarJson ?? '{}');
  }

  function policyStatements(): Record<string, string> {
    const policies = synthIdentity().findResources('AWS::VerifiedPermissions::Policy');
    const out: Record<string, string> = {};
    for (const policy of Object.values(policies)) {
      const name = (policy.Properties as { Name?: string }).Name ?? '';
      out[name] =
        (policy.Properties as { Definition?: { Static?: { Statement?: string } } }).Definition
          ?.Static?.Statement ?? '';
    }
    return out;
  }

  test('registers GalaxyIdentity::Action readAssignmentTarget (User principals only)', () => {
    // design › Security and IAM › Cedar reference schema: readAssignmentTarget
    // applies to User principals only (an M2M client never lists eligible
    // assignment targets) against the AssignmentTarget resource type. No permit
    // is added to the Identity stack (the project-management stack's
    // ProjectManagementReadAssignmentTarget permit is task 6.2).
    const schema = cedarSchema();
    const action = schema.GalaxyIdentity.actions.readAssignmentTarget;
    expect(action).toBeDefined();
    expect(action.appliesTo.principalTypes).toEqual(['User']);
    expect(action.appliesTo.resourceTypes).toEqual(['AssignmentTarget']);
    expect(schema.GalaxyIdentity.entityTypes).toHaveProperty('AssignmentTarget');
  });

  test('declares the GroupQueue, GroupTarget and AssignmentTarget entity types (empty records)', () => {
    // design › Security and IAM › Cedar reference schema: the three new
    // decision resources are declared entity types; GroupQueue and GroupTarget
    // join the actions' appliesTo below. Reference-only (validation OFF).
    const schema = cedarSchema();
    for (const entity of ['GroupQueue', 'GroupTarget', 'AssignmentTarget']) {
      const declaration = schema.GalaxyIdentity.entityTypes[entity];
      expect(declaration).toBeDefined();
      expect(declaration?.shape?.type).toBe('Record');
      expect(Object.keys(declaration?.shape?.attributes ?? {})).toHaveLength(0);
    }
  });

  test('readProjectData applies to GroupQueue and manageProjectAssignment to GroupQueue and GroupTarget', () => {
    // design › Security and IAM › Cedar reference schema: readProjectData's
    // resourceTypes gains GroupQueue; manageProjectAssignment's resourceTypes
    // gain GroupQueue and GroupTarget; every delivered entry and its order is
    // preserved (principalTypes unchanged).
    const schema = cedarSchema();
    const read = schema.GalaxyIdentity.actions.readProjectData;
    expect(read.appliesTo.principalTypes).toEqual(['User', 'Client']);
    expect(read.appliesTo.resourceTypes).toEqual([
      'ProjectCollection',
      'ProjectRecord',
      'UnassignedQueue',
      'MyFollowUps',
      'GroupQueue',
    ]);
    const manage = schema.GalaxyIdentity.actions.manageProjectAssignment;
    expect(manage.appliesTo.principalTypes).toEqual(['User']);
    expect(manage.appliesTo.resourceTypes).toEqual([
      'ProjectRecord',
      'ProjectAssignmentRule',
      'ProjectChecklistTemplate',
      'UnassignedQueue',
      'GroupQueue',
      'GroupTarget',
    ]);
    for (const r of [...read.appliesTo.resourceTypes, ...manage.appliesTo.resourceTypes]) {
      expect(schema.GalaxyIdentity.entityTypes).toHaveProperty(r);
    }
  });

  test('validation stays OFF, the Identity policy count stays 23 and no policy mentions the new resources', () => {
    // task 6.1: additive reference-schema entries only — no policy is added to
    // the Identity stack; every delivered statement stays byte-identical and no
    // policy text references the new group-assignment action or resource types.
    const template = synthIdentity();
    template.hasResourceProperties('AWS::VerifiedPermissions::PolicyStore', {
      ValidationSettings: { Mode: 'OFF' },
    });
    const policies = template.findResources('AWS::VerifiedPermissions::Policy');
    expect(Object.keys(policies)).toHaveLength(23);
    const statements = Object.values(policyStatements());
    for (const statement of statements) {
      expect(statement).not.toContain('readAssignmentTarget');
      expect(statement).not.toContain('GroupQueue');
      expect(statement).not.toContain('GroupTarget');
      expect(statement).not.toContain('AssignmentTarget');
    }
  });
});
