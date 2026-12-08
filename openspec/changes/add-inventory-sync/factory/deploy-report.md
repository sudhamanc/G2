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