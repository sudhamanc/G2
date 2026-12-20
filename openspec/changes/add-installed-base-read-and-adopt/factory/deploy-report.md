# Deploy report — add-installed-base-read-and-adopt (tasks 10.1 / 10.2)

**Status: BLOCKED — no deploy performed.** The `Galaxy-dev-Identity` stack cannot be
deployed additively: it carries an out-of-scope, never-deployed identity-access split
that would destroy 51 live resources. Deploy halted at the diff gate (before any
`cdk deploy`), pending factory/human arbitration (board red-flag **m-2401**).

## 1. Preflight (all green)

| Check | Result |
|---|---|
| `aws sts get-caller-identity --profile aws-toolkit` | OK — account `203407759531`, `AccountFullAccessRole` |
| `aws freetier get-account-plan-state` | `FREE` / `ACTIVE`, ~$186.22 credits remaining |
| `CDKToolkit` bootstrap (us-east-2) | `CREATE_COMPLETE` |

## 2. Synth + nag

`npx cdk synth` (all 28 stacks) succeeds; **cdk-nag `AwsSolutionsChecks` clean** for the
five target stacks (no violations). The only synth notice is a pre-existing construct
annotation on `Galaxy-dev-Orchestration/PlanItemFunction` (durability replacement) — not
part of this change, not in the deploy set.

## 3. Diff gate — the blocker

`npx cdk diff` over the design's five-stack set
(`IntegrationHub → Identity → InventorySimulator → InventorySync → ProductOrdering`):

- **`Galaxy-dev-Identity`: 51 destroys** — the entire `identityAccessManagement` surface
  (`IdentityApi`, 21 routes, 21 integrations/permissions, `IdentityFunction`, exec
  role/policy, 2 log groups, stage, `IdentityApiUrl` output). Plus 2 creates
  (`operateNotificationsAccess`, `productOrderAuditReadAccess` — other changes) and 8
  updates (PolicyStore schema, M2MProvisioner, Migration, Seed, OrderOperationsSeed).
- **The other four stacks: 0 destroys in their own sections** (IntegrationHub 3 creates /
  9 updates; InventorySync 15 creates / 6 updates — additive). The "51 destroys" shown in
  each of their diffs is the **Identity dependency's** section, not their own.

### Root cause

The identity-access split (commit `2a2349c3`, *add-notification-service* task 8.4,
2026-12-16) moved `identityAccessManagement` out of `IdentityStack` into a new
`Galaxy-dev-IdentityAccess` stack. The split is committed but **never deployed** —
`Galaxy-dev-IdentityAccess` is absent from AWS (`describe-stacks`). The installed-base
design (12-14/15) and runbook §3s predate the split (12-16) and specify "five stacks, no
drift"; they never anticipated it.

### Why Identity cannot be skipped

The four installed-base Cedar policies (`infra/lib/inventory-sync-stack.ts` L334-353)
reference `GalaxyIdentity::Action::readInstalledBase / submitAdoptionBatch /
manageAdoptionBatch / viewAdoptionBatch`. Those actions are registered **only** by
Identity's `buildCedarSchema()` PolicyStore update. Verified Permissions validates a
policy against the store schema at creation, so **Identity (schema) must deploy before
InventorySync (policies)**. Identity is therefore in the mandatory path — and deploying it
as-is is destructive.

## 4. Recommended resolution (for arbitration)

- **Option A (recommended):** add `Galaxy-dev-IdentityAccess` to the deploy set so the
  split lands as a clean **move** (Identity loses the IA resources; IdentityAccess
  recreates them; the IA API stays served). Caveat: this deploys the
  *add-notification-service* change's infra — a scope decision.
- **Option B:** defer the whole installed-base deploy until the notifications change
  deploys its infra (stalls this critical path).

## 5. What was NOT done (blocked)

- No `cdk deploy` (halted at the diff gate — nothing created, changed or destroyed).
- No registry read-op seeding (`scripts/register-inventory-simulator.py`).
- No 13-leg smoke, no per-function env-wiring check, no pinned Cedar cases (10.2).
- No cost/idle-cost assessment (no resources added).

## 6. Rollback / cleanup

N/A — no deploy performed; no resources created. Nothing to clean up.

## 7. Board record

- Red-flag **m-2401** (blocker, owner factory) — this finding + recommendation.
- m-2355 / m-2356 (board-ui security challenges) acked; m-2018 answered for this deploy.