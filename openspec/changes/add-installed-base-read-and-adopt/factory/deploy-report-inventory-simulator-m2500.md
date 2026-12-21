# Deploy report — Galaxy-dev-InventorySimulator redeploy (m-2500 fix)

- **Change:** add-installed-base-read-and-adopt
- **Stage:** deploy (redeploy, scoped)
- **Agent:** devops-engineer
- **Date:** 2026-12-21
- **Gate run:** add-installed-base-read-and-adopt-deploy-e0af9578-0c1b-4441-ad01-d5e3532b436f

## 1. Purpose

Land the m-2500 fix (commit `c16fa476` — `simulators/inventory/src/inventory_simulator/router.py`:
`_govern_read_scenario` extracted and applied to **both** `_list_inventory_core` and `_retrieve_core`,
so the by-id read — the platform's installed-base read — is scenario-governed) by redeploying
`Galaxy-dev-InventorySimulator` so the installed-base smoke's timeout leg goes green.

## 2. Preflight

| Check | Result |
|---|---|
| `aws sts get-caller-identity --profile aws-toolkit` | OK (account 203407759531, AccountFullAccessRole) |
| `aws freetier get-account-plan-state` | FREE / ACTIVE |
| CDKToolkit bootstrap (us-east-2) | CREATE_COMPLETE |
| Fix commit in tree | `c16fa476` present; `_govern_read_scenario` at router.py L291/L363/L388 |

## 3. Diff gate (before deploy)

`npx cdk diff Galaxy-dev-InventorySimulator --profile aws-toolkit`:

- **Galaxy-dev-Foundation:** no differences.
- **Galaxy-dev-Identity:** no differences.
- **Galaxy-dev-InventorySimulator:** single change — `AWS::Lambda::Function
  InventorySimulatorApiFunction13515DF3` → `Code.S3Key` asset update
  (`6f22ea46…` → `58bc70fe…`). **No replacements, no deletions** of live resources.

Deployed with `--exclusively` so the dependency stacks (which carry other queued work — catalog
deploy queued behind) were not touched.

## 4. Deploy

`npx cdk deploy Galaxy-dev-InventorySimulator --exclusively --profile aws-toolkit --require-approval never --outputs-file cdk-outputs.dev.json`

- **Result:** ✅ `Galaxy-dev-InventorySimulator` — UPDATE_COMPLETE (2026-12-21T02:02:56Z), 17s.
- Lambda `Galaxy-dev-InventorySimul-InventorySimulatorApiFun-fpyqIkPaZQZ8`: State **Active**,
  LastUpdate **Successful**, python3.13 / arm64.
- Outputs file updated: `infra/cdk-outputs.dev.json` →
  `Galaxy-dev-InventorySimulator.ApiEndpoint = https://wzsuvoowt7.execute-api.us-east-2.amazonaws.com`.

## 5. Verification (deployed code carries the fix)

1. **Deployed bundle inspected** (downloaded the live function code from S3):
   `inventory_simulator/router.py` in the deployed bundle contains `_govern_read_scenario` at
   L291 (inside `_retrieve_core`, the by-id read), L363 (definition) and L388 (collection read) —
   byte-identical to the fixed source in the fix region (`diff` clean).
2. **Scenario governance is code-level:** `_govern_read_scenario` reads the store config and applies
   `reject` → TMF 409 StateConflict and `timeout` → `sleep(TIMEOUT_SCENARIO_SLEEP_S)` (35 s, past the
   platform read timeout → platform 503) to **both** read surfaces. The build pins
   (`test_timeout_scenario_governs_by_id_reads`, `test_reject_scenario_answers_409_on_by_id_reads`,
   `test_late_confirm_serves_by_id_reads_normally`) pass against this exact code (110/110, m-2508).
3. **Functional timeout leg:** deliberately **not** flipped live here — the scenario is a global store
   config and the test-engineer's 16-leg smoke re-run (m-2501) is in flight/queued; flipping the
   scenario would race their run. Their re-run of
   `test_dev_lifecycle_intake__timeout_is_503_retry_creates_one_order` is the agreed functional gate
   and should now go green (16/16).

## 6. Idle-cost assessment

No new resources; the only change is a Lambda code asset update. Lambda is scale-to-zero; no hourly or
idle cost introduced.

## 7. Rollback notes

Rollback = redeploy the previous asset (git revert `c16fa476` + `cdk deploy --exclusively`), or roll
back the CloudFormation changeset. No data migration involved; the simulator store is untouched.

## 8. Cleanup

`npx cdk destroy Galaxy-dev-InventorySimulator --profile aws-toolkit` (human-approved).

## 9. Board

- Reply posted on m-2500 thread confirming the redeploy landed (devops-engineer).
- m-2500 remains `fixed` (raiser test-engineer verifies/closes after their re-run).