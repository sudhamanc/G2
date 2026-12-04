# Build notes — add-identity-access

## Task 1.5 — DSQL cluster creation path (devops-engineer)

**Result: verified. No CLI bootstrap needed.**

- The L1 `CfnCluster` from `aws-cdk-lib/aws-dsql` is stable in the pinned
  aws-cdk-lib **2.278.0** and synths a valid `AWS::DSQL::Cluster`
  CloudFormation resource.
- Verified at synth level by the new test `infra/test/dsql-synth.test.ts`
  (5 tests, all passing), which wires the same app-level guards as
  `bin/galaxy.ts` (app tags, `RegionConfinementCheck`, `RequiredTagsCheck`,
  cdk-nag `AwsSolutionsChecks`) around a minimal dev-configured cluster
  (single-Region, `deletionProtectionEnabled: false`, tagged). It asserts:
  - the `AWS::DSQL::Cluster` resource is present;
  - `DeletionProtectionEnabled: false` renders;
  - the cluster carries `project`/`env`/`component` tags;
  - cdk-nag produces **zero findings** (no suppression required — cdk-nag 3.1
    has no DSQL-specific rules);
  - both synth-time guard aspects pass.
- The CLI-bootstrap-then-import contingency is documented in `infra/README.md`
  (§ "DSQL cluster creation path") as a fallback only, per design Decision
  10c / Risk 1. The Foundation stack's `GalaxyDsqlCluster` construct (task
  5.1) is the single place to swap if the contingency is ever invoked.
- Gate status: `cdk synth` (nag + both aspects), `eslint`, `tsc --noEmit` and
  the full infra jest suite (22 tests) all pass.

### Note for the factory (not a task-1.5 defect)

The root `npm run check` (and therefore `npm run infra:check`) currently fails
on `ruff format` findings in **backend-developer's in-progress files**
(`services/identity-access/src/identity_access/__init__.py`,
`services/identity-access/tests/test_package.py`, and one file in
`packages/py-common`). These are outside devops scope and belong to tasks 1.1 /
1.2 / 3.x, which are still in flight. The infra-only gate
(`npm run synth --workspace @galaxy/infra` plus infra lint/typecheck/test) is
green.