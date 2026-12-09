# Deploy note — inventory-simulator hub-registry registration (TEST-IS-6 / board m-0380)

Stage: deploy · Agent: devops-engineer · Date: 2026-12-08 · Env: dev (us-east-2, profile aws-toolkit)
Change: add-inventory-sync · Worktree/branch: `integration-hub` @ `change/add-integration-hub`

## 1. The gap and its resolution

`add-inventory-sync` › Migration Plan step 4 ("register the simulator in the hub
registry as the source of truth") was not executed at deploy time, so the
integration-hub system registry was empty and **every inventory-sync dispatch leg
failed with the hub's `UNKNOWN_SYSTEM`** ("no live registry entry
'inventory-simulator'") — TEST-IS-6, board m-0380.

**Status: the registry entry now exists and resolves.** `GET
<hub>/tmf-api/integrationHubManagement/v5/integrationSystem/inventory-simulator`
→ 200 (mode `simulator`, `baseUrl` = the InventorySimulator `ApiEndpoint`,
operation `applyInventoryUpdate` → `POST /tmf-api/productInventory/v4/product`,
`completion: sync`, `externalRefPath: $.id`, plus a poll `status` config;
`auth` = api-key `X-Api-Key` → the hub-managed-namespace secret
`galaxy/dev/integration-hub/registry/inventory-simulator/api-key`; `callback` =
webhook hmac-sha256 → `…/registry/inventory-simulator/callback-hmac`). The entry
was created through the hub **management API** (the Studio path: save-time SSRF +
namespace validation + an immutable `hub_system_version` audit row), not a raw
DSQL write.

The API-key secret in the hub-managed namespace is a **mirror** of the simulator's
own `galaxy/dev/inventory-simulator/api-key` (value verified identical) so the hub
and the simulator agree on `X-Api-Key` (TM-IS-01 split-secret topology). The
callback secret is created by the `Galaxy-dev-InventorySimulator` stack in the
hub-managed namespace.

## 2. Verification — one dispatch leg (economical)

`GALAXY_RUN_CLOUD_TESTS=1 uv run pytest tests/integration/test_inventory_sync_dev.py -k "reject"`
(run from the `inventory-sync` worktree — it carries the harness-fixed suite +
the complete 18-stack outputs file; the `integration-hub` worktree's outputs file
predates the InventorySync/InventorySimulator/IntegrationHub stacks).

**Result: `UNKNOWN_SYSTEM` is gone — the registry entry resolves.** The instruction
is stamped `assignedSystemId: inventory-simulator` and the dispatch reaches the
simulator (simulator CloudWatch logs show `POST /tmf-api/productInventory/v4/product`
for both the initial dispatch and the operator retry, with no auth failure).

**But the leg still fails — a NEW, previously-masked defect (see §3).** The exit
criterion "the entry resolves" is met; the leg does not yet pass end-to-end.

## 3. New defect surfaced by the fix — simulator responds 400 (NOT a registry issue)

`lastError: "target responded 400"`; the instruction ends `failed`. Evidence:

- A **direct** `POST` to the simulator's product endpoint with a valid TMF637
  `Product` body (same `X-Api-Key`, same `Idempotency-Key` header shape) returns
  **201** — the endpoint, the API key, the SSRF path and the parse are healthy.
- The **dispatched** body (via the hub `/invoke`) returns **400**. The simulator's
  only 400 path in `apply_update` is a body-parse `ValueError`
  (`domain.apply_scenario_body`), and its only strict check is a present,
  non-empty `productOrderItem` — which `inventory_sync.dispatch.build_product_body`
  does emit. The hub forwards `request.payload` unmapped (the operation carries no
  `requestMapping`; `evaluate_optional(None, …)` passes the payload through), and
  the seam `_post` serialises it correctly.

So the body the hub forwards differs from a valid TMF637 body (or arrives empty) —
a **dispatch-body / hub-forwarding defect**, previously masked because the dispatch
never reached the simulator (UNKNOWN_SYSTEM). **Owner: backend-developer** (the
inventory-sync dispatch adapter and/or the hub invoke body-forwarding path). This
is outside the devops registry scope; the registry entry itself is correct.

## 4. Codification (reproducible on a fresh deploy)

**Mechanism: the committed idempotent script + a runbook step** (the handoff's
third option). `scripts/register-inventory-simulator.py` (commit `0e81510`) reads
the live CFN outputs, signs in as the admin user, checks the registry and POSTs any
absent entry — re-running it on a fresh deploy recreates the registration.

**Why not a declarative seed CR (the preferred option):** the registry entry's
`auth.secretArn` must be the **exact** ARN of the hub-managed-namespace API-key
secret. That secret is currently a **manual mirror** (Secrets Manager appends a
random suffix; it is not a `Galaxy-dev-InventorySimulator` stack output), so the
HubSeed stack has no cross-stack reference to it. A seed CR would also have to
replicate the registry write path (version snapshot + soft-delete revive,
`repository.create_system`). The clean fix — the InventorySimulator stack creating
the API-key secret **in the hub-managed namespace** (single source of truth, like
the callback secret it already creates there) — **cannot be applied without a
deploy window**: the stack would then collide with the existing manual mirror
(`SecretAlreadyExists`) on the next `Galaxy-dev-InventorySimulator` deploy unless
the mirror is deleted in the same window. Raising as a follow-up (§6), not worked
around.

### Runbook step — fresh dev deploy

1. Deploy `Galaxy-dev-InventorySimulator`, `Galaxy-dev-IntegrationHub`,
   `Galaxy-dev-Identity` (the script reads their outputs).
2. Ensure the hub-managed API-key mirror exists:
   `galaxy/dev/integration-hub/registry/inventory-simulator/api-key` with the same
   value as `galaxy/dev/inventory-simulator/api-key` (the simulator stack creates
   the latter; copy its value — dev placeholder, no rotation). The callback secret
   `…/registry/inventory-simulator/callback-hmac` is created by the simulator stack.
3. `AWS_PROFILE=aws-toolkit .venv/bin/python scripts/register-inventory-simulator.py`
   (idempotent; `--dry-run` to preview). Exit 0 = entry present.

## 5. What is verified vs. pending

- **Verified:** the registry entry exists + resolves (no UNKNOWN_SYSTEM); the
  dispatch reaches the simulator; the API-key mirror value matches.
- **Pending (backend-developer):** the 400 on the dispatched body (§3) — until it
  is fixed the dispatch legs cannot confirm end-to-end.
- **Pending (follow-up):** `inventory-simulator-2` (the assignment-switch leg names
  it; it has no hub-managed secrets yet, so the script skips it — the assignment
  leg passes without it because assignment validity is enforced at dispatch, not at
  PUT).

## 6. Follow-ups raised on the board

1. **400 on the dispatched body** (§3) — owner backend-developer; the registry fix
   unmasked it.
2. **Codify the API-key secret in IaC** — move `galaxy/dev/inventory-simulator/api-key`
   into the hub-managed namespace in the InventorySimulator stack (single source of
   truth) + extend the HubSeed seed CR to seed the registry entry; needs a deploy
   window + deletion of the manual mirror in the same window.
3. **`inventory-simulator-2`** — create its hub-managed secrets + register it (the
   design's "switch to a second registered system" demo story).

## 7. Idle-cost / rollback

No new resources were created by this task (the registry entry + the mirror secret
already existed; the script only verified/registered). No hourly/idle cost added.
Rollback: `DELETE <hub>/tmf-api/integrationHubManagement/v5/integrationSystem/inventory-simulator`
(soft-delete) — but leave it in place; it is required by the dispatch legs.