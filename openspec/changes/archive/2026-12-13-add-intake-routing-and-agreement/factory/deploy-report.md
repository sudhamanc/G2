# Deploy report — add-intake-routing-and-agreement (task 10.1)

- **Date:** 2026-12-13 (UTC)
- **Deployed by:** devops-engineer (opencode factory, deploy stage)
- **Environment:** dev — project 203407759531, region **us-east-2**, profile `aws-toolkit`
- **Preflight:** `aws sts get-caller-identity` OK (AccountFullAccessRole);
  `aws freetier get-account-plan-state` → FREE / ACTIVE (~$194.70 credits
  remaining); `CDKToolkit` CREATE_COMPLETE in us-east-2.
- **Branch/commits:** `main` after merging `integrate/g2-publish`
  (merge commit `51766004`; backup branch
  `backup/main-pre-merge-g2-publish-2026-12-12`). The merge reconciled the
  dev baseline (which carries add-orchestration) with this change
  (red-flag m-1401, human-approved option (a)); conflicts resolved keeping
  BOTH lineages (bin/galaxy.ts, product-ordering-stack.ts + its test).

## 1. Stacks and status

Deployed in the design's order (one human-approved `cdk deploy`, CDK ordered
the stacks by dependencies; Identity added for the `manageIntakeRules`
reference-schema entry of task 7.1):

| Stack | Status | Notes |
|---|---|---|
| Galaxy-dev-IntegrationHub | UPDATE_COMPLETE | router code (path-param substitution + registry save-time validation), product-ordering client id in the seam audience (4th caller), migrations bundle 0013–0015 |
| Galaxy-dev-ComponentIdentities | UPDATE_COMPLETE | provisioner bundle refresh only (no resource changes — the product-ordering M2M client already existed) |
| Galaxy-dev-Identity | UPDATE_COMPLETE | reference schema gains `manageIntakeRules` + `IntakeRoutingRule`/`ContractedValueValidationRule` entity types (orchestration entries preserved by the merge) |
| Galaxy-dev-ProductOrdering | UPDATE_COMPLETE (after one failed attempt — see §2) | ContentSeed + HubCallerSeed CRs, `catalogManagerManageIntakeRules` policy, `GALAXY_HUB_URL`/`GALAXY_AGREEMENT_SYSTEM_ID` on API+consumer |
| Galaxy-dev-CpqSimulator | UPDATE_COMPLETE | agreement route + api-key secret + scoped GetSecretValue |

`cdk synth` was nag-clean before deploy; the diff showed **zero destroys**
(the pre-merge diff in m-1401 is resolved by the merge).

## 2. The failed first attempt + migration-CR pattern defect (deploy-step workaround)

The first `cdk deploy` **failed and auto-rolled-back** Galaxy-dev-ProductOrdering:
the new `ContentSeed` custom resource ran `product_ordering.seed.lambda_handler`
against a DSQL cluster that still lacked the rule tables —
*"Product-ordering intake rules seed failed"*.

**Root cause (a deploy-mechanism defect, not a code defect):** the migration
custom resources carry `properties: {}` ("CFN never re-invokes this resource
on a no-change re-deploy"), so when the migrations lambda's **bundle** gained
files (product-ordering 0013–0019; integration-hub 0013–0015), the already-CREATE_COMPLETE
custom resources were never re-invoked and the new migrations never applied.
This is the first change to add migrations to an already-deployed migration
lambda.

**Workaround applied (a deploy step, per the galaxy-aws-deploy skill's
"custom resource or deploy step"):**

1. `aws lambda invoke` on the IntegrationHub MigrationFunction (its bundle was
   already updated by the successful stack deploy) → `{"status": "migrated",
   "applied": 3}` — hub 0013 (DROP kind CHECK), 0014 (ADD … NOT VALID),
   0015 (`ALTER TABLE ASYNC … VALIDATE CONSTRAINT`; the async validate job was
   waited on per RC-IA-4).
2. `aws lambda update-function-code` on the ProductOrdering MigrationFunction
   to the new asset (the rollback had reverted it) + `aws lambda invoke` →
   `{"status": "migrated", "applied": 7}` — product-ordering 0013–0019 incl.
   the corrected 0019 grammar; both async VALIDATE jobs completed inside the
   runner's wait (the applied count is returned only after the waits).
3. Re-deployed Galaxy-dev-ProductOrdering → UPDATE_COMPLETE; ContentSeed
   seeded the default rule set (five routing + two validation rules,
   `seeded: true`, verified via the API — §5) and HubCallerSeed seeded the
   product-ordering `hub_caller` row (mode http, NULL callback — sync read).

**Follow-up (factory):** the empty-properties migration CRs need a re-invocation
mechanism for future bundle changes (e.g. a bundle-version property) — a
one-time manual invoke is not repeatable.

## 3. Endpoints (from infra/cdk-outputs.dev.json, refreshed via merge-cdk-outputs.mjs)

- ProductOrdering API: `https://2mqr2tfovf.execute-api.us-east-2.amazonaws.com`
  (`ApiEndpoint`; base `/tmf-api/productOrderingManagement/v5`)
- IntegrationHub API: `https://kqq901odkf.execute-api.us-east-2.amazonaws.com`
  (`ApiUrl`; seam `/invoke`, `/poll`; management `/tmf-api/integrationHubManagement/v5`)
- CpqSimulator API: `https://tqwg6ahlk2.execute-api.us-east-2.amazonaws.com`
  (control `/_sim/cpq`; agreement surface `/tmf-api/agreementManagement/v5`)
- OrderIntakeStub API (unchanged): `https://fc5n3l2qu0.execute-api.us-east-2.amazonaws.com`

## 4. The agreement-system registry entry

`scripts/register-agreement-simulator.py` ran against dev (idempotent; second
run `[skip] … already registered` + `[verify]`):

- **Entry** `agreement-system` — `kind: agreement`, `mode: simulator`,
  `baseUrl` = the CpqSimulator ApiEndpoint, `auth: {type: api-key,
  headerName: X-Api-Key}`, `timeouts: {connectMs: 3000, readMs: 15000}`, one
  operation `getAgreement` (`GET /tmf-api/agreementManagement/v5/agreement/{id}`,
  completion `sync`, `pathParams: {id: agreementId}`), no mappings; created
  HTTP 201.
- **Secrets** (hub-managed namespace, values never printed):
  `galaxy/dev/integration-hub/registry/agreement-system/api-key` (mirrored from
  `galaxy/dev/cpq-simulator/api-key`) and `…/callback-hmac` (generated
  placeholder; contract-required, unused for a sync read).
- **Verified:** the `kind=agreement` management filter returns
  `agreement-system` (script self-check + smoke check + runbook §3).
- **Repoint seam verified** (runbook §3a): PATCH `mode: live` + `baseUrl` +
  `auth.secretArn` → 200, version history records the switch (version 2,
  `changedFields: [auth, baseUrl, mode]`, actor); rollback PATCH restored
  `mode: simulator` + the original secret ARN. **Discrepancy for docs:** the
  runbook's example `baseUrl` (`https://agreements.example-telco.com`) does not
  resolve, so the save-time SSRF guard rejects it `400 SsrfBlocked: hostname
  does not resolve` — the seam was verified with a resolvable host instead.
  The runbook example should use a resolvable host or state the expected 400.
- The throwaway `…/api-key-live` verification secret was deleted
  (1-day recovery window).

## 5. Smoke results

### 5.1 scripts/smoke-test.mjs (extended for task 10.1) — 3/4 checks pass

- health + the three unauthenticated-401 probes: ✓ (as delivered).
- **kind=agreement filter** → returns `agreement-system` ✓
- **mis-routed rejection** → `tpl-misrouted-12site` recorded `rejected`,
  `responseStatus: 400`, `reason: IntakeRoutingRejected`, message names the
  fired rule ("More than ten sites requires the agreement path", siteCount 12) ✓
- **hub path-param invoke** → `POST /invoke` as the product-ordering M2M
  client, `getAgreement` with payload `{agreementId: "agr-1"}` → `completed`
  with the TMF651 agreement (`data.id == agr-1`) ✓ — proves the audience gate,
  the `hub_caller` row, registry secret resolution, path-parameter substitution
  and the simulator's `X-Api-Key` surface end to end.
- **agreement-path accept** → `tpl-agreement-5site` **rejected**
  `400 InvalidInput`: *"productOrderItem[0] references product specification
  version 'ps-1' which does not exist in the published catalog"* ✗ — **a build
  gap, not a deploy defect:** design › Test design hooks requires
  "*the product specifications the templates + agreements reference (ps-1, …)
  must exist and be active (the catalog-validation seed)*", but no seed code
  anywhere creates `ps-1` (verified repo-wide: it exists only in unit-test
  fixtures; the product-catalog seed CR seeds only the `catalogManager` role
  row). Routed to backend-developer. Everything upstream of catalog validation
  worked (the order was routed to the agreement path, the reference carried).
- The simulator target was pointed at ProductOrdering for the two submission
  checks and **restored** to the OrderIntakeStub afterwards.

### 5.2 scripts/register-agreement-simulator.py — runs (one fix + one docs note)

- Ran successfully (create 201 + kind-filter verify; idempotent re-run skips).
- **Fixed in this deploy (commit below):** the callback-secret creation used
  `create_secret(GenerateSecretString=…)`, which the environment's botocore
  rejects — now generated client-side (`secrets`, letters+digits; value never
  printed).
- **Docs note:** the runbook's bare `python3 scripts/register-agreement-simulator.py`
  fails without boto3 on this machine; `AWS_PROFILE=aws-toolkit uv run --with
  boto3 python scripts/register-agreement-simulator.py` works. Tech-writer to
  align the runbook (or vendor the dependency).

### 5.3 The 13 cloud-marked integration tests (task 8.2 — first run against dev)

Run with `GALAXY_RUN_CLOUD_TESTS=1`:

- **test_product_ordering_dev.py:** first post-deploy run **27 passed,
  1 skipped**. The skip is the same ps-1 gap: the agreement-path test order
  (catalog spec UUID) is correctly rejected `400 ContractedValueViolation`
  ("agreement 'agr-1' has no contracted item for product specification
  '1aae1456-…'") — the agreement read + validation ran end to end; the test
  treats it as "seed data not provisioned". Re-runs showed flaky,
  state-dependent failures (idempotency/dedupe tests colliding with records
  left by earlier runs/suites) — **test isolation on live dev state**, routed
  to test-engineer.
- **test_integration_hub_dev.py:** **17 passed, 1 skipped**. The skip's guard
  (GET the entry with an **M2M** token) got a non-200 even though the entry is
  registered and readable with the admin token (verified two ways) — likely an
  M2M-vs-management-API auth mismatch in the test; routed to test-engineer.
- **test_cpq_simulator_dev.py:** **7 failed, 17 passed** (reproduced twice):
  - 6 submission-flow tests: the **OrderIntakeStub returns a py-common
    contained-500** for the simulator's TMF622 submissions (sync and async),
    deterministically. The stub stack was NOT touched by this deploy and its
    code is identical across both merged lineages; the stub function's log
    streams exist but read back empty, so the exception detail is unavailable.
    Not an infra defect of this change — routed to test-engineer/stub owner
    for triage.
  - `test_dev_agreement_control__admin_protected`: **test bug** — it calls the
    control endpoint (`/_sim/cpq/agreements`) through `agreement_call`, which
    prefixes the TMF agreement base path, so the request hits
    `/tmf-api/agreementManagement/v5/agreements` → `404 NotFound` instead of
    the control API's `401`. Direct probes confirm the deployed API is correct:
    control without token → `401 MissingToken`; agreement surface without
    `X-Api-Key` → `401` (independent auth, D15). Routed to test-engineer.

### 5.4 scripts/demo-cpq-simulator.py

- Checks 1–2 pass (unauthenticated 401; PM 403 fail-closed, scenario
  unchanged). It then **fails at check 3** (happy submission → stub) — the
  same stub contained-500 as §5.3.
- **Gap:** the script contains no agreement-path / mis-routed flows, although
  task 6.3's verify line says it "exercises the agreement-path and mis-routed
  flows end to end". Routed to backend-developer (the agreement/mis-routed
  verification currently lives in smoke-test.mjs §5.1, which does exercise
  both).

### 5.5 Tech-writer runbook commands (docs/runbooks/intake-routing-and-agreement.md)

All sections verified against dev **as written**, with one discrepancy (§4
above, the §3a example host):

- §0 prerequisites (outputs + admin sign-in) ✓ — except the registration
  script's bare `python3` (§5.2 docs note).
- §1 rule-set reads ✓ — the five default routing rules (incl. site-count
  `gt 10`) + two validation rules, `seeded: true`, evaluation order.
- §2a create (201, `seeded: false`) ✓; §2b disable (200) + re-enable ✓;
  §2c re-threshold (200) + restore ✓; §2d reorder (200) ✓; §2e validation-rule
  create (201) + disable ✓. (There is no delete — the two rules created during
  verification are left **disabled**; the site-count rule is restored to
  `enabled, gt 10`; the seeded set is untouched.)
- §3 entry read + kind filter ✓; §3a repoint + version history + rollback ✓
  (with the resolvable-host substitution noted above).
- §3b agreement state control ✓ — suspend/re-activate `agr-1` (200 each);
  ad-hoc `agr-9` seed (201; left in place — the simulator has no agreement
  delete endpoint).

## 6. Resources created by this deploy

- Galaxy-dev-ProductOrdering: `ContentSeed` CR (+ function, provider, role,
  log group), `HubCallerSeed` CR (+ function, provider, role, log group),
  `CatalogManagerManageIntakeRules` Cedar policy; env additions on the API +
  consumer functions; new migrations bundle (0013–0019) in the migration
  lambda asset.
- Galaxy-dev-CpqSimulator: `ApiKeySecret`
  (`galaxy/dev/cpq-simulator/api-key`), the
  `/tmf-api/agreementManagement/v5/{proxy+}` route + integration permission,
  the scoped (exact-ARN, no wildcard) `GetSecretValue` statement.
- Galaxy-dev-IntegrationHub: product-ordering client id in both audience
  joins; new router + migrations bundles (0013–0015).
- DSQL data: hub 0013–0015 + product-ordering 0013–0019 applied; 5 routing +
  2 validation default rules; product-ordering `hub_caller` row.
- Registry: `agreement-system` entry + 2 registry-namespace secrets.
- Identity reference schema: `manageIntakeRules` + 2 entity types.

## 7. Idle-cost assessment

**No hourly or idle-cost compute was added.** Everything new is Lambda
(scale-to-zero), one API Gateway route (pay-per-request), two Cedar policies
(free), DynamoDB on-demand (unchanged), and three Secrets Manager secrets
(~$0.40/month each — the cpq api-key, the registry api-key mirror, the
registry callback-hmac placeholder). No VPC/NAT/provisioned concurrency/
always-on resources (AGENTS.md §7). Plan state: FREE, ACTIVE.

## 8. Rollback notes

- Stacks: `npx cdk destroy <stacks> --profile aws-toolkit` removes the
  additive resources (dev removal policy DESTROY). The registry entry + its
  secrets are data (not CFN) — delete them via the management API/console if a
  full teardown is wanted.
- Behavioural rollback (design › Migration Plan step 6): the hub change is
  additive; routing/agreement logic is behind the rule set — **disabling all
  rules restores accept-all** (no deploy-time flag); the simulator agreement
  surface is inert until a registry entry points at it; the registry entry is
  repointable/removable at runtime (no deploy).
- The migration-CR workaround (§2) applied forward-only migrations; they are
  idempotent (schema_migrations ledger) and re-running is a no-op.

## 9. Cleanup command

```bash
cd infra && npx cdk destroy Galaxy-dev-IntegrationHub Galaxy-dev-ComponentIdentities Galaxy-dev-Identity Galaxy-dev-ProductOrdering Galaxy-dev-CpqSimulator --profile aws-toolkit
```

(human-approved prompt; destroys only this change's additive resources — the
orchestration resources from the merged baseline are unaffected.)

## 10. Issues routed (owners)

1. **backend-developer (blocking the agreement-path smoke):** the design's
   catalog-validation seed must contain `ps-1` (active) — nothing seeds it
   (repo-wide verified). Until then smoke check 3 and the agreement-path
   integration test fail on `InvalidInput`/`ContractedValueViolation` seed
   mismatch. Also: `scripts/demo-cpq-simulator.py` lacks the agreement/mis-
   routed flows task 6.3's verify line claims.
2. **test-engineer:** CPQ control-endpoint test uses the TMF base path (404
   vs 401 — test bug, deployed API verified correct); stub contained-500 on
   simulator submissions (6 tests + demo check 3 — stub runtime, logs
   unreadable); live-state test isolation (flaky re-runs); hub-suite skip
   guard uses an M2M token against the management API.
3. **factory:** the empty-properties migration CRs do not re-invoke when a
   bundle changes — a re-invocation mechanism is needed for future migration
   additions (this deploy used a manual deploy-step invoke).
4. **tech-writer:** runbook §3a example host is unresolvable (SSRF guard
   400s it); registration-script command needs `uv run --with boto3` (or the
   dependency vendored).

## 11. Fix cycle (2026-12-13, second pass — closes deploy-2 / test-3 / deploy-4)

The factory routed three items back to devops (board m-1422 / m-1429 /
m-1431 / decision m-1432). All three are closed; the deploy gate's smoke
criterion now passes 4/4.

### 11.1 deploy-2 — the catalog-validation seed, wired + deployed + verified

- The backend delivered the seed in code (commit `cc3e8f45`:
  `services/product-catalog/src/product_catalog/seed.py` — deterministic
  UUIDv5 id `2649e528-4c24-5fdf-a6b7-995c8d204650`, ACTIVE at version 1,
  `ON CONFLICT DO NOTHING`, CFN `lambda_handler`; the CPQ templates + agr-1
  reference that UUID, commit `17f389ce`) but it was not wired into a stack.
- **Wired** per the ContentSeed precedent: `Galaxy-dev-ProductCatalog` gains
  a `ContentSeed` custom resource (`Custom::GalaxyProductCatalogContentSeed`,
  `product_catalog.seed.lambda_handler`, DSQL-connect-only role, dependent on
  the migrations CR) + the jest assertion (commit with this report).
- **Deployed:** `cdk deploy Galaxy-dev-ProductCatalog Galaxy-dev-OrderIntakeStub`
  (one human-approved prompt) → both `UPDATE_COMPLETE`; the ContentSeed CR ran
  (`CREATE_COMPLETE`).
- **Verified:** `GET /productSpecification/2649e528-…` returns the demo spec
  ("OTT Security + DIA bundle", `lifecycleStatus: active`, version 1);
  **`scripts/smoke-test.mjs` passes 4/4** — the agreement-path submission is
  now `completed` with `intakePath=agreement` + `agreementReference agr-1`.
- **State repair required (documented):** the CPQ simulator's stored demo
  templates/agreements were STALE — seeded before the `17f389ce` fix (they
  referenced the `ps-1` slug) and the get-or-create `seed_all` never refreshes
  them. Deleted the 21 stale `TEMPLATE#`/`SCENARIO#`/`AGREEMENT#` items from
  `cpq-simulator-state` (CONFIG + submission history kept) and re-seeded via
  `POST /_sim/cpq/seed` (6 templates + 3 agreements rebuilt from the current
  bundle). **Pattern note for the factory:** the CPQ seed CR shares the
  empty-properties defect (§2) — bundle changes to seed data do not re-run it,
  and `seed_all` cannot refresh existing items; a force-refresh or a CR
  property bump is the durable fix.

### 11.2 test-3 — OrderIntakeStub redeployed (m-1429)

- `Galaxy-dev-OrderIntakeStub` redeployed in the same approved deploy; both
  functions (`StubIntakeApiFunction`, `StubRecorderFunction`) rebuilt from the
  current bundling (LastModified 2026-12-13T04:04:51Z).
- **Verified:** demo check 3 (happy submission → stub) passes — a real order
  is recorded and the stub-orders read proves exactly one order; the 6 CPQ
  submission-flow cloud tests pass (suite **19/19**).
- **12-08 batch sweep (m-1429's ask):** the other functions last deployed
  2026-12-08 are healthy — the aws-cdk framework-internal functions
  (MigrationProvider/SeedProvider ServiceRoles) are not uv-bundled, and the
  rest were exercised by their own SUCCESSFUL deploys (their custom resources
  need boto3/DSQL and would have failed the stack if the bundle were broken).
  The stub's broken functions are not CR handlers — nothing exercised them at
  deploy time, which is why the breakage went unnoticed until the cloud tests.

### 11.3 deploy-4 — the CPQ demo script's agreement flows (m-1431 plan, m-1432 reassignment)

- `scripts/demo-cpq-simulator.py` now carries the agreement-path + mis-routed
  flows (check **7b**, wired after check 7 per the plan): resolves
  `Galaxy-dev-ProductOrdering.ApiEndpoint` (optional — `--product-ordering-url`
  flag; the flows skip with a note when absent, TM-03 guard applied), points
  the simulator's targetUrl at product-ordering, seeds the demo agreements,
  submits `tpl-misrouted-12site` (expects recorded `rejected`/400/
  `IntakeRoutingRejected`) and `tpl-agreement-5site` (expects `completed` +
  `intakePath=agreement` + `agreementReference agr-1`), and restores the
  targetUrl to the stub.
- **Re-runnability fix:** a `normalize_config` setup step resets
  scenario/failure-rate/channel to the seeded defaults — an interrupted run
  previously left `scenario: invalid-payload` behind and broke the next run's
  check 2.
- **Verified:** the script exits 0 end to end (all checks 1–9 + 7b), including
  the stub-dependent checks 3–7 (post-§11.2) and both new agreement flows.

### 11.4 Cloud-suite re-run status (for the final cloud re-run)

- `test_cpq_simulator_dev.py`: **19/19 pass** (the 6 stub-submission tests +
  the control-endpoint test fixed in `7c523d21`).
- `test_integration_hub_dev.py`: 6/8 pass. Two failures, both test-fixture
  issues (reported to test-engineer, not edited):
  1. `test_dev_registry_agreement_kind_entry_created_and_filterable` — the
     fixture creates `agreement-system-it` reusing the suite's shared demo
     secret ARN, but the hub's save-time validation pins `auth.secretArn` to
     `registry/<systemId>/` (correctly, per contract) → 400. The fixture needs
     a secret under `registry/agreement-system-it/` (or an existing entry id).
  2. `test_signed_callback_completes_correlation_row_exactly_once` — the
     receiver reports `{'result': 'duplicate'}`: live-state dedupe from earlier
     runs (the m-1423 isolation finding; the suite's no-teardown convention).
- `test_product_ordering_dev.py`: ~25/28 pass; the agreement-path test PASSES
  in isolation (the seed fix works). Remaining failures are state-dependent:
  1. `test_dev_default_routing_rule_set_readable` — **caused by devops
     leftover state:** the runbook §2a verification (first pass) created the
     rule "Priority orders stay transactional" (`6ae26126-…`, since DISABLED —
     there is no delete endpoint), so the collection has 6 rules and the test's
     exact-count-5 assertion fails. The test should filter `seeded` (its
     docstring is about the DEFAULT set) or the factory must accept the
     disabled leftover. Reported to test-engineer.
  2. `async_same_natural_key` / `concurrent_duplicates` (+ occasional
     agreement-path/cancellation flakiness in full-suite runs) — the known
     live-state identity pollution (m-1423 finding 3); passes in isolation.
- Final verdict: the deploy gate's own criterion (smoke-test.mjs 4/4) PASSES;
  the remaining suite failures are test-stage items for the test-engineer's
  final cloud re-run.

### 11.5 Fix-cycle commits / artifacts

- `infra/lib/product-catalog-stack.ts` (+ test): the ContentSeed CR wiring.
- `scripts/demo-cpq-simulator.py`: check 7b + normalize_config + doc updates.
- `openspec/changes/add-intake-routing-and-agreement/factory/deploy-report.md`:
  this section.
- Runtime state changes (not code): the `cpq-simulator-state` seed-item
  refresh (§11.1); the `Galaxy-dev-ProductCatalog` + `Galaxy-dev-OrderIntakeStub`
  deploys.