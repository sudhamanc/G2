# Deploy report — D2: per-type apply operations in the inventory system registry (add-installed-base-read-and-adopt)

- **Stage:** deploy (D2, board m-2486) · **Agent:** devops-engineer · **Date:** 2026-12-21
- **Commits:** `06ad450b` — feat(scripts): declare per-type apply operations + guard --dry-run PATCH (this handoff). Backend D2 dispatch `a5842db1` and Cedar role rename `dbc59cc0` were already committed; this handoff deployed them.

## 1. What was asked

Declare `applyServiceInventoryUpdate` + `applyResourceInventoryUpdate` on the inventory system
registry so the backend's per-type dispatch (`hub_adapter.APPLY_OPERATIONS`, a5842db1) resolves in
dev, and fold in the m-2335 dry-run guard (the `--dry-run` flag was only guarding the CREATE path —
the registry merge-PATCH ran regardless, so a dry-run mutated the live registry).

## 2. Changes made

### 2.1 `scripts/register-inventory-simulator.py` (commit 06ad450b)

1. `entry_for()` (create path) now declares all three apply operations: `applyInventoryUpdate`
   (product, preserved verbatim), `applyServiceInventoryUpdate`
   (POST `/tmf-api/serviceInventory/v4/service`), `applyResourceInventoryUpdate`
   (POST `/tmf-api/resourceInventoryManagement/v4/resource`) — each `transport: rest`,
   `method: POST`, `completion: sync`, `externalRefPath: $.id`, identity (no mappings). Matches the
   backend's `APPLY_OPERATIONS` map exactly.
2. Sibling `_ensure_apply_operations(sid, token, mgmt, existing, dry_run)` added to the
   `_ensure_read_operations` merge-PATCH pattern (both delegate to a shared `_patch_operations`
   helper): idempotent merge — existing operations preserved verbatim + the two missing appended,
   `application/merge-patch+json`, skips when both names are already declared. Called from `main()`
   alongside `_ensure_read_operations` for existing entries.
3. **m-2335 fix:** both the CREATE and the registry merge-PATCH paths now honour `--dry-run` — in
   dry-run mode the would-PATCH body is printed instead of sent, so a dry-run is strictly read-only.

### 2.2 `Galaxy-dev-InventorySync` redeploy (deploy action, no code change)

The **deployed** InventorySync bundle was **pre-D2** (single `APPLY_OPERATION` constant, no
`APPLY_OPERATIONS` map) — the first repro attempt 400'd because the backend still sent
`applyInventoryUpdate` for the service entry (the simulator's product path rejected the service
body). Redeployed `Galaxy-dev-InventorySync --exclusively` to land a5842db1. `--exclusively` per the
D1 precedent: the dependency stacks (EventHub, IntegrationHub, Foundation, Identity,
ComponentIdentities) carry pending changes from other queued work and must not be preempted.

The stack template also carried the arbitrated Cedar role rename (`dbc59cc0`,
`order-operations` → `orderOperations` — the hyphenated role matched no Cognito group, so the
role-keyed permits failed closed). It ships with this stack; it is a reviewed, tested platform-hygiene
fix (jest 638/638), not unreviewed work.

## 3. Stacks and status

| Stack | Action | Status |
|---|---|---|
| Galaxy-dev-InventorySync | `cdk deploy --exclusively` (D2 code bundle + Cedar rename) | ✅ UPDATE_COMPLETE |
| (registry seeding) | `scripts/register-inventory-simulator.py` (script run, not a stack) | ✅ HTTP 200 patch |

Deploy time ~50 s. CFN: stack UPDATE_COMPLETE. No replacements, no deletions.

## 4. Endpoints (unchanged)

- InventorySync API: `https://2rg7tclrs2.execute-api.us-east-2.amazonaws.com`
  (`Galaxy-dev-InventorySync.ApiEndpoint`).

## 5. Registry live state (verified)

`GET /tmf-api/integrationHubManagement/v5/integrationSystem/inventory-simulator` → **nine operations**:

| Operation | Method | Path |
|---|---|---|
| applyInventoryUpdate | POST | /tmf-api/productInventory/v4/product |
| applyServiceInventoryUpdate | POST | /tmf-api/serviceInventory/v4/service |
| applyResourceInventoryUpdate | POST | /tmf-api/resourceInventoryManagement/v4/resource |
| getProductInventoryById / listProductInventory | GET | product by-id / collection |
| getServiceInventoryById / listServiceInventory | GET | service by-id / collection |
| getResourceInventoryById / listResourceInventory | GET | resource by-id / collection |

- `[patch] inventory-simulator: declared the two per-type apply operations (HTTP 200)`.
- **`inventory-simulator-2` is NOT in the live registry** (GET 404) and its hub-managed secrets
  (`…/registry/inventory-simulator-2/api-key` / `callback-hmac`) are absent, so the script skips it on
  the create path. Pre-existing state (the script's docstring flags the secrets as a follow-up not
  required by TEST-IS-6). Only `inventory-simulator` (the dispatch source-of-truth) is patched.
  Flagged on the board (m-2486 reply) in case the assignment-switch leg needs the second entry.

## 6. Smoke results

- **D2 repro leg (the exit criterion):** `GALAXY_RUN_CLOUD_TESTS=1 uv run pytest
  tests/integration/test_installed_base_dev.py -k valid_batch` → **PASS** (service adoption entry
  resolves `applyServiceInventoryUpdate` through the seam and lands on its per-type path; batch
  completes).
- **Full 16-leg suite sanity run:** 13/16 pass. The 3 deterministic failures are **outside devops
  scope and not caused by this change** (raised as red-flag m-2496):
  1. `test_dev_om_inv_04…` + `test_dev_lifecycle_intake__timeout…` — the suite pins product spec
     version `ee2ff0aa-fe4d-5c52-a316-25bac14436df`, now `retired` (retired by
     add-catalog-effective-dates-and-promotion, deployed separately) → product-ordering 400s
     "retired versions are not available for new sales". Cross-change catalog-data issue.
  2. `test_dev_adoption__cancel_dispatched_batch_is_409_past_ponr` — pre-existing test race
     (`StateConflict` vs `PastPointOfNoReturn`; the cancel handler returns PastPointOfNoReturn only
     while `inProgress`, and sync completion rolls the batch up before the cancel lands). Failed
     identically pre-D2 → **not a regression**.
  - 2 lifecycle-intake legs (`active_entry`, `unknown_entry`) were flaky in the first full run but
    pass in isolation / on re-run.
- The test engineer re-runs the full smoke (review-request m-2497).

## 7. Resources created

**None.** The deploy updated the existing `Galaxy-dev-InventorySync` stack (4 Lambda code bundles +
2 Cedar policy definitions). The registry seeding added two operation declarations to an existing
registry entry (configuration rows, not billable resources). No new stacks, tables, queues or
endpoints.

## 8. Idle-cost assessment

**No hourly or idle-cost resources.** Everything is serverless (Lambda on-demand, API Gateway
per-request, DSQL on-demand). The two new registry operations are configuration, not provisioned
capacity. Nothing added to the idle bill.

## 9. Rollback notes

- **Registry:** the script is idempotent and additive. To roll back, PATCH the entry's `operations`
  array back to the prior seven (drop the two apply ops) via the same management API — or re-run an
  earlier revision of the script. Low risk.
- **InventorySync code:** a5842db1 is additive (the `APPLY_OPERATIONS` map + `apply_operation()`);
  the product operation is preserved verbatim, so pre-D2 behaviour for product entries is unchanged.
  Reverting would require redeploying the pre-D2 bundle; not recommended (the D2 dispatch is the
  fix). The Cedar rename (dbc59cc0) is a correctness fix — reverting would re-break the
  role-keyed permits.
- CloudFormation rolled back nothing (UPDATE_COMPLETE); no stack deletion was performed.

## 10. Cleanup command

```
npx cdk destroy Galaxy-dev-InventorySync --profile aws-toolkit
```

(Only if the human decides to tear this stack down; it is part of the larger dev stack set — the
full-teardown destroy list lives in `docs/runbooks/deploy-dev.md`.)

## 11. Board

- m-2486 answered in-thread (m-2494). m-2335 fixed (m-2495, `fix --by devops-engineer`).
- Red-flag m-2496 (retired-spec + cancel race, out-of-scope smoke blockers). Review-request m-2497
  to test-engineer.