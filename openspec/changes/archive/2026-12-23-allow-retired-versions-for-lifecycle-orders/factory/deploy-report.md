# Deploy report — allow-retired-versions-for-lifecycle-orders (task 5.1, re-run)

**Stage:** deploy · **Agent:** devops-engineer · **Date:** 2026-12-23 (UTC)
**Verdict:** **PASS.** The CPQ simulator redeploys with the updated retired templates
(d7ffd53e), the installed-base estate the templates reference is seeded, and the
retired-versions smoke re-runs **GREEN** — the previously-failing accept legs
(PO-4/PO-5) and previously-blocked revision legs (PO-10/PO-11) now pass, the
rejection legs stay byte-exact, and PO-12's app behavior is proven (its suite leg
is blocked by an unrelated test-harness bug, m-2079). This unblocks the first
archive of the change.

> This report supersedes the 2026-12-17 report (which returned `CHANGES_REQUESTED`
> on the bundled installed-base conflict). That conflict is resolved: the factory
> decision m-2083 / human decision m-2287 (option a) sequenced the installed-base
> chain (now live on dev — installed-base archived, its smoke 16/16) and the
> backend-developer's template update (d7ffd53e, board m-2651/m-2652) added the
> `installedBaseReference` the retired templates were missing.

---

## 1. What was deployed (this re-run)

Task 5.1's original three stacks (ProductCatalog, CpqSimulator, ProductOrdering)
were deployed 2026-12-17 and are live. This re-run needed **only the CPQ
simulator** redeployed — the template update (d7ffd53e) lives in
`simulators/cpq/src/cpq_simulator/seed.py`, which rides the CpqSimulator bundle.
The ProductCatalog lifecycle-demo seed spec and the ProductOrdering action-aware
rule were already deployed and verified live (prior report §5-§6).

| Stack | Status | Updated (UTC) | Change content |
|---|---|---|---|
| `Galaxy-dev-CpqSimulator` | UPDATE_COMPLETE | 2026-12-23T06:42:32Z | code-only: `CpqSimulatorApiFunction` + `SeedFunction` S3Key (the updated retired templates); seed CR `contentHash` 3b77daa9e1244241 → b9453019e37d6321 |

Deploy command (human-approved via the opencode prompt):

```bash
cd infra && npx cdk deploy --exclusively Galaxy-dev-CpqSimulator \
  --profile aws-toolkit --require-approval never
```

Deployment time 27.27 s (total 53.03 s). `--exclusively` (the established pattern —
the stack's upstream dependencies are already deployed; deploying them would touch
unrelated stacks). Outputs file refreshed via `node scripts/merge-cdk-outputs.mjs
Galaxy-dev-CpqSimulator` (the m-2515 lesson — no `--outputs-file` overwrite; the
file keeps all 26 stacks, no drift: the CpqSimulator outputs are unchanged).

## 2. Endpoints (from `infra/cdk-outputs.dev.json`)

| Stack | Endpoint |
|---|---|
| CpqSimulator | `https://tqwg6ahlk2.execute-api.us-east-2.amazonaws.com` (base `/_sim/cpq`) |
| InventorySimulator | `https://wzsuvoowt7.execute-api.us-east-2.amazonaws.com` (base `/_sim/inventory`) |
| ProductOrdering | `https://2mqr2tfovf.execute-api.us-east-2.amazonaws.com` (base `/tmf-api/productOrderingManagement/v5`) |
| ProductCatalog | `https://k7ya8kysg5.execute-api.us-east-2.amazonaws.com` (base `/tmf-api/productCatalogManagement/v5`) |

All unchanged from the prior deploys (same API Gateway resources). The simulator's
`targetUrl` already points at the ProductOrdering endpoint (config persisted in the
state table; the re-seed ran `restore_config=False`, `configCreated=false`).

## 3. Preflight, synth and diff

- `aws sts get-caller-identity` — live (AccountFullAccessRole, 203407759531);
  `aws freetier get-account-plan-state` — FREE/ACTIVE (182.55 credits remaining);
  `CDKToolkit` bootstrap present in us-east-2 (CREATE_COMPLETE).
- `npx cdk synth` — **exit 0, nag-clean** (cdk-nag `AwsSolutionsChecks` runs as a
  synth-time policy plugin). The one construct annotation
  (`Galaxy-dev-Orchestration/PlanItemFunction` durability) is pre-existing and not
  in the deployed stack.
- `npx cdk diff --exclusively Galaxy-dev-CpqSimulator`: **no replacements, no
  deletions** — code-only S3Key updates on the two functions + the seed CR's
  `contentHash` property delta. The diff flagged the CR "may be replaced"; CFN
  performed an **UPDATE** (the handler was re-invoked — see §4).
- **Idle-cost assessment: no new resource with an hourly or idle cost.** The only
  changes are Lambda code updates on two existing functions (pay-per-use). Idle
  cost posture unchanged.

## 4. Seed verification — the get-or-create subtlety (the m-2078 fix worked, but the stale rows had to go first)

**The m-2078 contentHash fix worked:** the seed CR `Custom::GalaxyCpqSimulatorSeed`
now carries `contentHash: bundledContentHash(seedFunction.entry)`. The template
update changed the bundled `seed.py`, so the contentHash changed and CloudFormation
**re-invoked the seed handler** during the deploy (CFN events: `CpqSimulatorSeed`
UPDATE_IN_PROGRESS → UPDATE_COMPLETE at 06:42). This is the durable fix for the
prior report §5 finding (the seed CR no longer stays un-re-invoked on a code-only
change).

**But the seed is get-or-create** (`store.put_template_if_absent` —
`ConditionExpression: attribute_not_exists(pk)`; an existing row is **never
overwritten**). The three retired templates were already live from the 2026-12-17
deploy **without** `installedBaseReference` (verified pre-deploy:
`GET /_sim/cpq/templates/tpl-retired-disconnect` → item with no reference). So the
re-invoked seed could **not** update them — re-seeding alone leaves the stale shape
in place.

**Action taken (in-scope, idempotent):** deleted the three stale `TEMPLATE#` rows
from the `cpq-simulator-state` table, then invoked the seed function directly:

```bash
# delete the three stale rows (pk = TEMPLATE#<id>, sk = TEMPLATE)
aws dynamodb delete-item --table-name cpq-simulator-state \
  --key '{"pk":{"S":"TEMPLATE#tpl-retired-disconnect"},"sk":{"S":"TEMPLATE"}}' ...   # (×3)
# re-seed (the CFN-provider onEvent handler runs the idempotent get-or-create on any non-Delete event)
aws lambda invoke --function-name Galaxy-dev-CpqSimulator-SeedFunctionD53A21F3-HjtrQwcqXs4v --payload '{}' ...
```

Result: `{"PhysicalResourceId": "cpq-simulator-seed", "Data": {"templatesSeeded": 3,
"scenariosSeeded": 0, "agreementsSeeded": 0, "configCreated": false}}`.

**Verified post-seed (live API):**

| Template | action | installedBaseReference |
|---|---|---|
| `tpl-retired-disconnect` | delete | `{id: svc-seed-0001, inventoryType: service}` ✓ |
| `tpl-retired-change` | modify | `{id: svc-seed-0001, inventoryType: service}` ✓ |
| `tpl-retired-revision-modify` | modify | `{id: svc-seed-0001, inventoryType: service}` ✓ |
| `tpl-retired-new-sales` | add | none ✓ (add/noChange skip the validation) |
| `tpl-retired-revision-add` | add | none ✓ |

`GET /_sim/cpq/scenarios` → **12** names including all five `retired-*` (scenarios
were unchanged by the update; the count was already 12).

> **Record for the factory:** the handoff's "invoke the SeedFunction directly so the
> updated templates are seeded" is necessary but **not sufficient** on its own — the
> get-or-create semantics mean the three already-seeded stale rows must be deleted
> first. This is a property of the delivered seed design (`seed.py` docstring:
> "an existing item is never overwritten"), not a defect; the delete-then-seed is the
> correct operator action for a template-shape change on an existing deployment.

## 5. Installed-base estate seeding

The inventory simulator's seeded estate clears on reset and its seed CR does not
re-run on a code-only change (the m-2077/deploy-2 lesson, restated in m-2651). The
platform validation (`accept.py` step 5b) checks the referenced entry's **existence
+ active state** only (it does not enforce customer/site equality), so the retired
templates' `svc-seed-0001` reference needs that entry seeded and active.

Seeded via the inventory simulator's control surface with the exact
`SEED_ENTRIES[0]` payload from `tests/integration/test_installed_base_dev.py`:

```bash
curl -s -X POST "$ISIM_BASE/seed" -H "Authorization: Bearer $ADMIN_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"entries": [{"inventoryType":"service","customerId":"cust-1","siteId":"site-1",
        "id":"svc-seed-0001",
        "item":{"@type":"Service","state":"active",
                "serviceSpecification":{"id":"7d2e3f4a-0000-4000-8000-000000000001","version":"1"},
                "place":[{"id":"site-1","role":"install"}]}}]}'
# → {"seeded": 1, "heldIds": ["inv-03ac924455d8", "svc-seed-0001"]}
```

**Verified read-back:** `GET
/tmf-api/inventorySyncManagement/v5/installedBase/serviceInventory/svc-seed-0001` →
200, `state=active`, `customerId=cust-1`, `siteId=site-1`, `sourceSystem=
inventory-simulator`, `readAt=2026-12-23T06:43:53Z` (stamped).

## 6. Smoke sequence results

Run against the deployed environment with the delivered dev suite
(`tests/integration/test_retired_versions_dev.py`, `GALAXY_RUN_CLOUD_TESTS=1`,
profile `aws-toolkit`). The suite now **runs** (the prior report §8.1 gating on
`Galaxy-dev-IdentityAccess` is resolved — that stack is deployed). **6/7 legs PASS.**

| Leg | Result | Evidence |
|---|---|---|
| retire lifecycle-demo spec (PATCH `lifecycleStatus: retired`) + PC-1 (readable, state exposed, content unchanged) | **PASS** | 200; `lifecycleStatus=retired`; name/family/bandwidthMbps 10-1000 intact |
| PO-4: `retired-disconnect` → 201 acknowledged + exactly one `ProductOrderCreateEvent` | **PASS** | 201 `acknowledged`; item cites the retired spec, action `delete`; one published outbox `ProductOrderCreateEvent` row |
| PO-5: `retired-change` → 201, retired reference retrievable | **PASS** | 201 `acknowledged`; item cites the retired spec, action `modify` |
| PO-6: `retired-new-sales` → 400 naming item/version/state/reason, nothing stored | **PASS** | 400 `InvalidInput`, message byte-exact: *"productOrderItem[0] references product specification version 'ee2ff0aa-…' which is in state 'retired'; retired versions are not available for new sales (item action 'add')"*; scoped order count 0 |
| PO-10: revision modify-onto-retired accepted, original unchanged | **PASS** | 201; revision references the original (supplements/supplementedBy both sides); original state + items identical apart from the relationship |
| PO-11: revision add-onto-retired rejected, original untouched | **PASS** | 400 naming the offending item + the version's state; original untouched |
| PO-12: async duplicate → permanent rejection, no order, deterministic re-send | **suite leg FAILS on a harness bug (m-2079); app behavior PROVEN via driver** | see below |

**The previously-failing accept legs (PO-4/PO-5) and previously-blocked revision
legs (PO-10/PO-11) are GREEN** — the `400 InstalledBaseValidationFailed` from the
prior report is gone. The retired rule is proven live with the updated templates.

### PO-12 — app behavior proven via driver (suite leg blocked by m-2079)

The suite's PO-12 leg fails on **two test-harness bugs** (m-2079, test-engineer
scope — flagged in the prior report §8.2/§8.3, acked, not yet fixed):
`_consumer_function_name` filters `"ConsumerFunction" in FunctionName` but the
deployed consumer name is truncated to 40 chars
(`Galaxy-dev-ProductOrderin-ProductOrderingConsumerF-HbY1kHrtnYQR`), so the
substring never matches (`IntegrationError`); and `_wait_for_rejection_logs` polls
`/aws/lambda/<fn>` but the consumer uses a **custom CDK log group**
(`Galaxy-dev-ProductOrdering-ProductOrderingConsumerFunctionLogGroupDF3201EC-…`).
**This is not an app defect.** I proved the app behavior with a driver that resolves
the function name via `"ConsumerF"` and the log group via the custom-group prefix,
reusing the delivered suite's helpers:

1. async submission (`retired-new-sales` over the SQS intake channel) → **201** recorded;
2. scoped order count stable at **0** (45 s stability window) — no order created;
3. consumer logged `outcome=rejected-permanent` (structured log, `entry=async`,
   `external_id` matched, `correlation_id` present) in the custom log group;
4. two re-sends of the identical submission (same `externalId` + `Idempotency-Key`)
   → both **400** with **byte-identical** bodies (the exact pinned message), no order.

**PO-12 DRIVER: PASS.** The only red in the whole smoke is the suite's PO-12 harness
bug; the factory/test-engineer should fix the two helpers (m-2079) so the delivered
suite runs green end-to-end.

## 7. Rollback

Per the HLD Migration Plan: redeploy the previous CpqSimulator build. The seeded
templates/scenarios are inert demo data (an un-retired demo spec breaks nothing);
nothing stored by the retired rule needs reversing. No data migration was applied by
this re-run. The lifecycle-demo spec is `retired` (terminal) — a re-run of the smoke
finds it already retired (PATCH 409 skipped); that is the documented re-run behavior.
The three deleted-then-recreated template rows are byte-equivalent to the updated
seed (the re-seed recreated them from the new bundle).

## 8. Cleanup

```bash
cd infra && npx cdk destroy Galaxy-dev-CpqSimulator --profile aws-toolkit
```

(Only on the human's cleanup decision. This re-run touched only CpqSimulator; the
change's original deploy also stood up ProductCatalog + ProductOrdering +
ComponentIdentities — a full teardown of the change would destroy those four, with
the ComponentIdentities caveat from the prior report §10.)

## 9. Board threads

- **m-2652** (backend-developer review-request — redeploy + re-smoke + seed): answered
  in-thread with the full smoke verdict (m-2654).
- **m-2651** (backend-developer template-update reply): acknowledged in the m-2652 reply.
- **m-2077** (my cross-change-conflict red-flag): **verified + closed** as raiser —
  resolved by the template update (d7ffd53e) + this deploy + the green re-smoke (m-2655).
- **m-2079** (my review-request to test-engineer — the three latent dev-suite bugs):
  replied with the re-smoke update (m-2656) — bug 1 (IdentityAccess gating) resolved
  by the deploy; bugs 2/3 (truncated consumer name, custom log group) still block the
  PO-12 suite leg; left open for test-engineer.
- m-2612/m-2613 (migration-runner challenges, parallel workstream): acked by me in a
  prior session; not this deploy's scope.