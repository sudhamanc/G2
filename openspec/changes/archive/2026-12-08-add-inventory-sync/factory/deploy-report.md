# Deploy report — add-inventory-sync (coupled with add-integration-hub)

Stage: deploy · Agent: devops-engineer · Date: 2026-12-08 · Env: dev (us-east-2, account 203407759531, profile aws-toolkit)

Both changes deployed in one coupled run. This report covers the inventory-sync stacks; the integration-hub report
is alongside it.

## 1. Stack statuses (all healthy — no rollback states)

| Stack | Status | Role |
|---|---|---|
| Galaxy-dev-InventorySync | CREATE_COMPLETE | HTTP API + router + SQS intake queue/DLQ + consumer + reconciliation sweeper + migrations/seed CR + 3 additive Cedar policies |
| Galaxy-dev-InventorySimulator | CREATE_COMPLETE | inventory source-of-truth stand-in (HTTP API + router + state table + 2 scoped secrets) |
| Galaxy-dev-ComponentIdentities | UPDATE_COMPLETE | additive `inventory-sync` publisher registry entry (shared) |
| Galaxy-dev-Identity | UPDATE_COMPLETE | additive `submitInventoryUpdate` / `manageInventoryAssignment` Cedar actions (shared) |
| Galaxy-dev-EventHub | UPDATE_COMPLETE | additive `inventory_sync_outbox` outbox registry (shared) |

All 18 `Galaxy-dev-*` stacks end CREATE_COMPLETE / UPDATE_COMPLETE.

## 2. Endpoints (from `infra/cdk-outputs.dev.json`)

- InventorySync `ApiEndpoint`: https://2rg7tclrs2.execute-api.us-east-2.amazonaws.com
- InventorySync `IntakeQueueUrl`: https://sqs.us-east-2.amazonaws.com/203407759531/galaxy-dev-inventory-sync-intake
- InventorySync `IntakeQueueArn`: arn:aws:sqs:us-east-2:203407759531:galaxy-dev-inventory-sync-intake
- InventorySync `SubmitterRoleArn`: arn:aws:iam::203407759531:role/galaxy-dev-inventory-sync-submitter
- InventorySimulator `ApiEndpoint`: https://wzsuvoowt7.execute-api.us-east-2.amazonaws.com

## 3. Deploy fixes made during the run (shared with the integration-hub report)

The two fixes that landed on this change's stacks:

1. **fa493a3 — Cedar statement balance.** `InventorySubmitUpdate` CfnPolicy failed Verified Permissions validation
   (unbalanced `)` after the submitter client id). Removed the stray paren; jest guards paren balance on all three
   Cedar statements.
2. **d4dedaa — dynamodb:Scan grant.** Inventory-simulator `/reset` → `store.delete_all()` 500'd with
   `AccessDeniedException` on `dynamodb:Scan` (the m-0015 missing-verb class). Added `dynamodb:Scan` to the
   simulator role's scoped grant; jest pins it.

(The other two fixes — e70aaab stage ordering, ea4023f DSQL DESC index — are on the integration-hub stacks; see
that report. The ea4023f source-of-truth parity gap is flagged to backend-developer as board red-flag m-0756.)

## 4. Seam flip (task 10.3, D16) — applied and verified

`GALAXY_HUB_SEAM='http'` + `GALAXY_HUB_URL` = the IntegrationHub `ApiUrl` output
(https://kqq901odkf.execute-api.us-east-2.amazonaws.com), set on all three InventorySync functions (API, consumer,
sweeper). Verified from the live Lambda config (see the integration-hub report §4 for the three function names).
The dispatch adapter (`HttpHubSeam`) now dispatches through the real hub, not the stub — this is the m-0345
resolution. Reversible: flip `GALAXY_HUB_SEAM` back to `'stub'` and redeploy.

## 5. Smoke + real-AWS legs

- `npm run smoke`: green.
- Real-AWS suite `tests/integration/test_inventory_sync_dev.py` (task 9.3): **5 passed / 9 failed**. The 9 failures
  are a **test-harness bug**, not a deploy defect: `_get_instruction` returns `is_call`'s 3-tuple
  `(status, body, headers)` while callers unpack 2 (`ValueError: too many values to unpack`). This is in `tests/`
  (test-engineer scope) — flagged, not fixed here. The auth/assignment legs that do not hit the buggy helper pass.
  An earlier transient `503 DeliveryActivationTimeout` on event-hub listener registration did not recur on re-run.
- The dispatch-dependent legs (happy-path confirmed, reject→fallout, timeout/late-confirm, type events,
  termination, assignment-switch redirect) are gated on this harness fix; the seam itself is verified applied (§4).

## 6. Cost check

No hourly- or idle-charged service added. All new resources are serverless / scale-to-zero (Lambda, API Gateway
HTTP, SQS, DynamoDB on-demand, EventBridge Scheduler, S3, Secrets Manager). The four new Secrets Manager secrets
are ~$1.60/month.

## 7. Rollback notes

- CloudFormation rolled back the failed CREATE automatically; nothing was left in a rollback state.
- Cleanup (human decision only): `npx cdk destroy Galaxy-dev-InventorySync Galaxy-dev-InventorySimulator --profile aws-toolkit`.
  Per the runbook, also revert the three additive entries (ComponentIdentities registry, Identity schema actions,
  EventHub outbox registry) and explicitly remove the `galaxy-dev-inventory-sync-m2m` client + its secret
  (provisioner Delete is a no-op — ADR-0004).

## 8. Tasks ticked

- 11.1 (preflight + deploy ComponentIdentities/Identity/EventHub/InventorySimulator/InventorySync) — done.
- 11.2 (smoke + cost check) — done.
## 9. Hub-router surgical redeploy + inventory-sync real-AWS suite re-run (dispatch-400 verification)

Run: 2026-12-08 ~07:50–08:06 UTC · devops-engineer · profile `aws-toolkit`, region `us-east-2`.

### 9.1 Hub-router redeploy (the Content-Length fix, 40835aa)

The inventory-sync dispatch-400 root cause was the hub's `PinnedHttpClient._send` omitting
`Content-Length`, so API Gateway delivered an empty body. Fixed in integration-hub commit
`40835aa` (`services/integration-hub/src/integration_hub/ssrf.py`, 3 regression tests, unit
suite 291 green). The deployed router still ran the old code.

Surgical redeploy (no `cdk deploy`, no other function/stack touched):

- Rebuilt the router bundle from the integration-hub worktree (`npx cdk synth
  Galaxy-dev-IntegrationHub`); verified the asset `cdk.out/asset.c60edc67…` contains the fixed
  `ssrf.py` (`conn.putheader("Content-Length", …)` at ssrf.py:329) and is complete (4725 files,
  ~72 MB unpacked).
- `aws lambda update-function-code` on
  `Galaxy-dev-IntegrationHub-RouterFunction6AC6EF3B-bR6YqiHaf3Nn` → **Successful**.
- `CodeSha256 = 42LjJqWfyLtFZbEBeNbYXGQXYwXejRZHt3oQ/cjoEsY=` matches the rebuilt zip's SHA-256
  (base64). Previous (old-code) sha was `WQiN2hrzQA0HJ9kvDk+e8gHO6A3v4g040CvUpZQ8D54=`.

**The dispatch fix is verified live:** dispatch now reaches the simulator — no leg fails with
`UNKNOWN_SYSTEM` or `target responded 400` any more.

### 9.2 Suite re-run — result: 4 failed / 9 passed / 1 skipped (418 s)

`GALAXY_RUN_CLOUD_TESTS=1 uv run pytest tests/integration/test_inventory_sync_dev.py -q` from
the inventory-sync worktree. The TEST-IS-6 registry entry and the dispatch-400 fix are both in
place, but the suite is **not** green: the working dispatch exposed **four further defects that
were previously masked** (those legs had failed earlier, at TEST-IS-6/7, before reaching these).
Each failing leg was re-run **in isolation** (fresh module-scoped simulator reset) to separate
product behaviour from cross-leg test interference:

| Leg | Isolated | Suite | Root cause (verified) | Owner |
|---|---|---|---|---|
| happy-path + events | **fail** | fail | **Harness.** Event is emitted exactly per the contract example (`data.event.product.status = "active"`); the leg reads `data.state`/`data.status` → `''`. `test_inventory_sync_dev.py:~990`. | test-engineer |
| reject → fallout → retry | **fail** | fail | **Simulator/product.** The retry re-dispatches with the **same Idempotency-Key**; the simulator caches the permanent 409 under that key (`simulators/inventory/.../apply.py:294`) and returns the cached original for a duplicate key (`:218`), so the retry gets the cached 409 → instruction re-`failed`, never `confirmed`. CloudWatch confirms the retry committed `failed→sent` (sentAt 08:02:06.493) then re-failed (updatedAt 08:02:06.850, `lastError 'target responded 409'`, attempts 0). | backend-developer |
| timeout same-key | **pass** | fail | **Harness (cross-leg contamination).** Passes alone. The suite assertion `len(applied) <= 1` counts **all** simulator records with `orderItemId=1` across legs (module-scoped reset; each leg has a unique `orderId` but the shared `orderItemId "1"`), so earlier legs' applied records inflate the count. | test-engineer |
| late-confirm polling | **pass** | fail | **Harness (same contamination).** Passes alone (reached `confirmed`); the global `len(applied) <= 1` count is inflated by prior legs. | test-engineer |

The 9 passes / 1 skip are unchanged from the prior run (auth surface, Cedar on commands +
assignment, assignment collection/read/switch, cancel-after-dispatch PONR, async same-key).
TEST-IS-7 (listener-activation 503) did **not** recur this run — the happy-path leg got past
listener registration and received both events.

### 9.3 Verdict

The hub-router redeploy is **done and verified** (dispatch reaches the simulator). The suite is
**not** green: the four remaining failures are **three test-harness defects** (happy-path event
path; timeout + late-confirm global-count contamination) and **one simulator defect** (409 cached
under the Idempotency-Key defeats the operator retry). None is a hub-router or infra issue. The
test-report cloud-suite verdict is therefore **not** flipped to PASS; the defects are routed to
their owners on the board. Task 9.3 stays unticked.
