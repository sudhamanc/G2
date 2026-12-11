# Deploy report — add-project-management-core (dev, us-east-2)

**Date:** 2026-12-09 · **Agent:** devops-engineer · **Mode:** deploy · **Env:** dev (account 203407759531, region us-east-2, profile aws-toolkit)

## 1. Scope of this deploy

The factory handoff required folding the **model-registry** and **billing-bridge** shared-stack
entries into this worktree before deploying, so the deploy would not CFN-drift the already-live
model-registry/billing-bridge resources out of the shared stacks.

### 1.1 The fold (merge `change/add-nrm-simulator-and-billing-bridge`)

Merge commit **702ad65** folded the billing-bridge branch (which already contained the
model-registry fold) into `change/add-project-management-core`. Conflicts resolved as **unions**
for every additive shared-stack entry:

| Shared stack | Entries kept after the fold |
|---|---|
| `Galaxy-dev-ComponentIdentities` (PUBLISHER_REGISTRY) | project-management **+** billing-bridge **+** model-registry (10 registry entries: 9 publishers + cpq-simulator; hub audience = 9 publishers) |
| `Galaxy-dev-Identity` (Cedar schema) | `readProjectData`/`manageProjectData` actions + `ProjectCollection`/`ProjectRecord` entity types **+** `submitBillingInstruction`/`manageBillingInstruction` + `BillingInstruction` **+** the five model-registry actions + `ModelProfile`/`AgentModelBinding`/`ModelRegistryAudit` |
| `Galaxy-dev-EventHub` (outbox registry) | `model_registry_outbox`, `billing_bridge_outbox` (live order preserved) **+** `project_outbox` appended |
| `infra/bin/galaxy.ts` | ProjectManagement + ModelRegistry + BillingBridge + NrmSimulator stack wiring all kept |

**Board-message ID collision:** the two branches independently allocated message ids
m-0772..m-0807. Resolution: the billing-bridge branch's versions kept their ids (its record runs
to m-0872); the PM branch's 36 messages were renumbered to **m-0873..m-0908** with thread refs
rewritten. `factory-board.mjs threads` parses the merged board cleanly (900 messages).

**uv.lock** regenerated with `uv lock` after the merge (adds `galaxy-project-management`).

### 1.2 Verification before deploy

- `npm run infra:check` — clean; `cdk synth` nag-clean (cdk-nag `AwsSolutionsChecks` as a
  validation plugin fails synth on any finding).
- `npm test --workspace @galaxy/infra` — **26 suites / 462 tests pass** (merged test files:
  registry-count expectations corrected to 10 entries / 9 audience members).
- `cdk diff` — purely additive: the live billing-bridge/model-registry entries are preserved
  (no removals); only project-management additions appear.

## 2. Stacks and status

| Stack | Action | Final status |
|---|---|---|
| Galaxy-dev-Identity | UPDATE (Cedar schema: +2 actions, +2 entity types) | UPDATE_COMPLETE |
| Galaxy-dev-ComponentIdentities | UPDATE (+project-management M2M client, +audience) | UPDATE_COMPLETE |
| Galaxy-dev-EventHub | UPDATE (audience + `project_outbox` in sweeper registry) | UPDATE_COMPLETE |
| Galaxy-dev-PartyAccount | UPDATE (+`projectManagementResolveReferenceClient` named-Client Cedar permit, +audience) | UPDATE_COMPLETE |
| Galaxy-dev-ProjectManagement | **CREATE (new)** | CREATE_COMPLETE |

All five target stacks ended UPDATE_COMPLETE / CREATE_COMPLETE. Post-deploy
`cdk diff` over the whole graph: **no differences** (re-deploy would be a no-op — task 9.1
criterion met).

### 2.1 Two deploy failures and fixes (both in-scope infra)

1. **PartyAccount UPDATE_FAILED (rolled back cleanly, UPDATE_ROLLBACK_COMPLETE):** the PM
   branch's `party-account-stack.ts` predated the party-account branch's Cedar-syntax fix
   **017cdd3** (bare type names are invalid in the VP resource slot; VP matches entityType
   strings literally, so `resource is <BareType>` belongs in the `when` clause). The deploy
   tried to revert the live (fixed) policies. Fix: cherry-picked 017cdd3 (**8734365**);
   redeploy UPDATE_COMPLETE.
2. **ProjectManagement CREATE_FAILED (first attempt):** the PM stack's own
   `readProjectData`/`manageProjectData` permits carried the same pre-fix typed-resource
   syntax. Fix: same correction applied (**8268d25**); redeploy CREATE_COMPLETE.

No stacks were deleted to work around failures; CloudFormation rolled back automatically.

### 2.2 Side effect observed

`Galaxy-dev-ProductOrdering` was redeployed during the ProjectManagement deploy run (Lambda
asset-hash churn from the merge's `uv.lock` regeneration — no source changes to
`services/product-ordering`). It converged to UPDATE_COMPLETE and the post-deploy diff shows
no differences. Harmless; noted for the record.

## 3. Endpoints (from `infra/cdk-outputs.dev.json`, refreshed via `scripts/merge-cdk-outputs.mjs`)

- **ProjectManagement API:** `https://qxxnzyqq9c.execute-api.us-east-2.amazonaws.com`
  (base path `/tmf-api/projectManagement/v5`; 16 contracted operations)
- **ProjectManagement delivery queue:** `https://sqs.us-east-2.amazonaws.com/203407759531/galaxy-eventhub-project-management`
- **PartyAccount API (updated):** `https://xbnjwbg0f4.execute-api.us-east-2.amazonaws.com`
- Outputs file refreshed for **all 22 Galaxy-dev-\* stacks** (no `--outputs-file` clobber).

The DSQL migration custom resource ran at deploy (eight tables + `project_outbox` + async
indexes, idempotent via the `schema_migrations` ledger) and the hub-listener registration
custom resource succeeded (stack CREATE_COMPLETE proves both; listener registration is
ensure-idempotent, so re-registration creates no duplicates).

## 4. Smoke results

- `npm run smoke` — **PASS**: baseline health HTTP 200 `status:"ok"` opaque version
  `a77be6daffb69d0b`; event-hub, product-catalog and service-catalog unauthenticated probes all
  return TMF-shaped 401 (`code=401 reason=MissingToken`).
- **ProjectManagement API auth leg (task 9.2):** unauthenticated GETs on
  `/tmf-api/projectManagement/v5/customerProject`, `/projectSite`, `/milestone` → TMF 401
  (`{"code":"401","reason":"MissingToken","status":401}`) — the new API is live and
  authenticated from day one.
- **Deferred to task 8.3 (separate test-engineer dispatch, per factory handoff):** the
  functional smoke legs — accept a CPQ order → customer project appears with sites/milestone,
  risk raise/close transitions, assigned-PM 200 vs unassigned-PM clean 403, per-site roll-up,
  jeopardy forward seam. Task 8.3 was NOT run and NOT ticked, as instructed.

## 5. Cost check

No hourly- or idle-charged service was added. The new stack's inventory: 6 Lambdas
(scale-to-zero), 1 API Gateway HTTP API (per-request), 2 SQS queues + DLQ (per-request),
5 CloudWatch log groups (14-day retention, per-GB), IAM roles/policies (free), 5 Verified
Permissions policies (no charge), 2 custom resources (invoked once at deploy). DSQL uses the
existing Foundation cluster (no new cluster). No VPC/NAT/MSK/Kinesis/ElastiCache/EC2.
Free-plan compliant (AGENTS.md §5/§7).

## 6. Rollback notes

- The deploy is additive: the only updates to live stacks are additive Cedar schema entries,
  one new M2M client, audience-list extensions and one new outbox table in the sweeper
  registry. Rolling back = `cdk deploy` the previous template per stack; no data was mutated
  (the migration CR is ledger-idempotent and additive).
- `Galaxy-dev-ProjectManagement` is new and can be destroyed independently:
  `npx cdk destroy Galaxy-dev-ProjectManagement --profile aws-toolkit`.

## 7. Cleanup command (exact)

```
npx cdk destroy Galaxy-dev-ProjectManagement --profile aws-toolkit
```

(destroying only the new stack; the shared-stack updates are additive and safe to keep. Full
teardown of the change's resources would additionally require reverting the additive entries —
not recommended; they are inert without the ProjectManagement stack.)

## 8. Commits

| Commit | Content |
|---|---|
| 702ad65 | merge: fold billing-bridge + model-registry branches (union of shared-stack entries; board renumber m-0873..m-0908; uv.lock regen) |
| 8734365 | fix(infra): cherry-pick 017cdd3 — party-account Cedar syntax (bare-type is-checks) |
| 8268d25 | fix(infra): project-management Cedar policies — bare-type is-checks (017cdd3 lesson) |
| (this commit) | deploy-report + tasks 9.1/9.2 ticked + board status |

---

## 9. Addendum — PM-DEFECT-2 fix (2026-12-09): product-ordering audience extension + DLQ redrive

**Defect.** PM-DEFECT-2 (blocker, board **m-0915**). The product-ordering API's
`GALAXY_AUTH_AUDIENCE` did not include the project-management M2M client
(`68htmahb3d6dfbujf6g59b2792`), so the PM event-fed consumer's product-order
read-back (its OWN M2M token, the service-ordering precedent) failed
**401 `InvalidAudience`** → every projection event was classified transient →
5 redeliveries → DLQ → the event-fed projection never materialized. Found by
the task 8.3 real-AWS run (1 passed / 13 errored).

**Fix (infra only; no service code touched; commit `793b4d7`).**
- `infra/lib/product-ordering-stack.ts`: added a `projectManagementM2mClientId`
  prop (consumed from ComponentIdentities `projectManagementClientId`, the same
  pattern as `serviceOrderingM2mClientId`) and appended it to the API function's
  `GALAXY_AUTH_AUDIENCE`.
- `infra/bin/galaxy.ts`: wired `projectManagementM2mClientId:
  componentIdentities.projectManagementClientId` into the ProductOrderingStack.
- `npx cdk synth` nag-clean; `cdk diff` showed **only** `ProductOrderingApiFunction`
  `GALAXY_AUTH_AUDIENCE` gaining the PM client `Fn::ImportValue` — no
  replacements, no deletions.

**Deploy.** `Galaxy-dev-ProductOrdering` redeployed → **UPDATE_COMPLETE**
(~12:44Z). Deployed audience is now
`1tcqhgke86atd82sm7vtdavg33,b3mvjfo0per8tkug354ivjl05,1prd7dumpke55abt59kosgcgal,68htmahb3d6dfbujf6g59b2792`
(PM client present). Outputs refreshed via `scripts/merge-cdk-outputs.mjs`
(endpoint unchanged).

**Verify.**
- PM M2M client-credentials token → `GET {PO_API}/productOrder/63732d4b-…` →
  **HTTP 200** (was 401 `InvalidAudience`); party-account leg still 200.
- DLQ redrive (2 messages back to `galaxy-eventhub-project-management`):
  `a3fb51ae` (order `63732d4b`, customer-a) → **processed**; the current-run
  event `96ad7846` (order `c79ffad5`, customer-a) failed `InvalidAudience` once
  at 12:45:29 (warm container on the pre-update env) → redelivered 12:50:29 →
  **processed**. **No new `InvalidAudience` errors** in the consumer log group.
- DLQ = 0, queue visible = 0.

**One remaining message — NOT a defect.** `a57bc254` (order `06ab4fa6`,
externalId `cpq-tpl-ott-dia-3site-36`) references customer **`party-acme`**,
which is not registered in party-account (`GET /reference/customer/party-acme`
→ 404 NotFound; `customer-a` → 200). It is a stale customer reference in a
throwaway test order from an older CPQ template (3site-36; the current
3site-37/38 templates use `customer-a`). The consumer correctly cannot resolve
it, so it will retry and DLQ — correct behavior for an unresolvable customer,
not an infra regression. (Whether "customer not registered" should be a
permanent/fail-fast classification instead of transient is a service-code
concern, out of devops scope.) The test engineer may purge it; the re-run
creates fresh customer-a orders, which process cleanly, and the customer-a
project is already materialized by the drained events.

**Idle-cost assessment.** None — the change is an environment-variable extension
on an existing Lambda; no new resources and no hourly-charged service.

**Design correction flag (owner technical-designer; design.md NOT edited here).**
design.md Migration Plan step 3 (lines 246–248) says the PM client id "folds
into the hub audience and `GALAXY_AUTH_AUDIENCE` automatically" — true for the
**hub** audience (derived from `PUBLISHER_REGISTRY`) but **false** for the
product-ordering API audience (an explicit prop list). The new prop makes it
true for the PO API. Flagged for a design addendum.

**Rollback.** Reverting commit `793b4d7` and redeploying `Galaxy-dev-ProductOrdering`
restores the previous audience; the change is additive and inert if reverted.
