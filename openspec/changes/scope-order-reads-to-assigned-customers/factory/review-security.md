# Security review: scope-order-reads-to-assigned-customers (code)

Mode: `code` (after tests pass). Inputs reviewed: `design.md` (HLD Security,
Detailed design Security and IAM, Error model, Data model, Handlers),
`specs/product-ordering/spec.md`, `specs/service-ordering/spec.md`,
`specs/identity-access/spec.md`, `contracts/openapi/product-ordering.yaml`
(1.5.0) and `contracts/openapi/service-ordering.yaml` (1.1.0),
`factory/threat-model.md` (all STRIDE rows, Galaxy checks, build-verification
points §8), `docs/adr/0049-*.md`, `docs/adr/0050-*.md`,
`docs/runbooks/scope-order-reads-to-assigned-customers.md`, both component
READMEs, the webhook/handoff restrictions in AGENTS.md §8.6, and the full
implementation diff `f2c3262e..dc014bde` (commits b79eee8f, 344575bf, 741de530,
dc014bde).

## Verdict

**PASS.** No blocker, major or minor security defect found. Every required
mitigation in the threat model and every Galaxy-specific security check is
implemented in the delivered code and covered by tests that were re-run fresh
in this checkout. No finding needs an owner action, so no challenge thread was
opened.

- Implementation digest (verified before and after review):
  `9f1b9eddc9f59265edad149b2acfc37aa3d656d8d6049513a0a239ca701c3064`
- Test run echoed from the assignment: `1b454850-aae9-4069-a74d-f86b9d729c5c:1`
- Validation: `npx openspec validate scope-order-reads-to-assigned-customers --strict` → PASS; digest unchanged after review.
- Board: no open threads addressed to `security-reviewer` for this run; no
  security finding posted (no blocker/major; no advisory findings).

## Findings

None (blocker / major / minor). The four pre-build threat-model advisories
TM-01..TM-04 are resolved in the implementation (verified in §3 below).

Advisory observations recorded, not defects and not requiring change:

- **Pre-existing dependency advisory (not introduced by this change).**
  `uvx pip-audit` against the exported workspace lockfile reports one known
  vulnerability: `pillow 13.0.0` — `CVE-2026-137940` (no fix version listed).
  `pillow` is a transitive dependency of the agent/ADK stack, not of
  product-ordering, service-ordering, identity-access or py-common; `uv.lock`
  and both `package-lock.json` files are unchanged by this change
  (`git diff --name-only f2c3262e..HEAD -- uv.lock package-lock.json` empty), so
  the change adds no dependency and no new risk. Recorded for the release
  owner; not a finding against this change.
- **Real-Verified-Permissions `containsAny` verification remains the Stage 11
  dev-smoke gate (accepted residual).** Local tests and the smoke self-check
  prove the request/context shape and the `_CONTAINS_ANY = False` fallback
  against a fake policy engine; the live dev smoke (task 10.2) is the first
  run against real Verified Permissions. This is the threat model's Open
  Question 1 / TM-04 and test-report's honest SKIP; no code defect.

## Threat-model build-verification points (§8) — verification result

| # | Point | Result | Evidence |
|---|---|---|---|
| 1 | Cedar text and schema | **Verified** | `infra/lib/identity-stack.ts:434-485` carries the five permits byte-identical to `design.md` lines 1039-1094; `principal is User` on all four new User permits, `principal is Client` only on `orderReadClient` (no `principal.roles` access); `orderReadUnrestricted` matches the four unrestricted roles or neither scoped role; both scoped record permits carry all four unrestricted-role negations and `context has targetCustomers && context.assignedCustomers.containsAny(context.targetCustomers)`; schema adds `readProductOrderData`/`readServiceOrderData` with `appliesTo` principal/resource types and the three entity types (`identity-stack.ts:1291`, `:1456`); `validationSettings.mode` stays `OFF` (`:265`); existing permits (`productOrderAuditReadAccess`, `adminFullAccess`, command permits) unchanged (append-only diff). `infra` jest 4 suites / 151 tests pass, including the exact statement, count (18 policies / 15 role-keyed / 12 `action ==` / 54 schema actions) and `principal is User/Client` assertions. |
| 2 | Real Verified Permissions smoke | **Pending Stage 11 (honest residual)** | `scripts/smoke_scope_order_reads.py` (live mode, `containsAny`, PM allow/deny, no-customer, mixed-role, client, forced deny, outage) is the Stage 11 operator gate; only `--self-check` (fake VP) was run. `_CONTAINS_ANY = True` (`order_scope.py:64`); the fallback switch is documented and unit-tested. |
| 3 | Handler order and counts | **Verified** | `orders.py:463,513` (product list/single), `relationships.py:262`, `cancellation.py:278`, `service-ordering/orders.py:387,401,488`, `cancellation.py:388`, `decomposition.py:970`: parse/validate (UUID 404 / `productOrderId` 400, paging/state/fields) → collection gate `authorize(read*On *Collection)` → load + effective keys in one `db.transaction` (404 unknown) → `order_read_item_authorize` with `resource_id` and sorted distinct `targetCustomers` → data. Gate precedes any load; loaded rows discarded on deny/503. VP call-count assertions (1 collection / 2 single-subresource / 0 malformed) pass in the re-run contract and unit suites. |
| 4 | Refusal integrity | **Verified** | Re-run `tests/security/test_scope_order_reads_to_assigned_customers.py` (144 pass) and `tests/contract/test_scope_order_reads_to_assigned_customers.py` (45 pass) include refusal-integrity over all 8 read ops: body keys ⊆ TMF Error keys, no order id/payload/external id/customer key/item substring, no `X-Total-Count`/`X-Result-Count`, `X-Correlation-Id` echoed, matching `identity_audit_entry` row (`request.denied`/`request.unavailable`, target `ProductOrderCollection`/`ServiceOrderCollection`/`ProductOrder:<id>`/`ServiceOrder:<id>`/`ServiceOrderDecomposition:<id>`, actor subject, correlation id); success reads write no audit row. Product/service security suites (100 passed) pin 403 on deny (no 200-on-deny test remains). |
| 5 | SQL and projection | **Verified** | All new SQL is fixed literal text with `%s`/`ANY(%s)` bound params (`repository.py` product-order `_LIST_SCOPED_CONDITION` at line 136, projection helpers at `:463-523`; service `_LIST_SCOPED_CONDITION` at line 103, helpers at `:438-460`); no f-string SQL in changed source (grep clean); `fields=` never reaches SQL; count/page share the condition list and param prefix (`repository.py:407-436` product, `:382-420` service); `service-ordering` only reads `product_order_customer` (grep: no INSERT/UPDATE/DELETE in `services/service-ordering/src`, no read of `product_order`/`order_payload`); AST read-only guard test `service-ordering/tests/test_repository.py:880` passes; accept (`accept.py:1562-1580`) and PATCH (`orders.py:833-865`) write projection in the same transaction. |
| 6 | Migrations | **Verified** | `services/product-ordering/migrations/0037-0040` exist and are byte-identical to `infra/lambda/product-ordering-migrations/src/galaxy_product_ordering_migrations/sql/` (diff -q all four same); `0037` composite PK, FK to `product_order(id)` no cascade, no `id` column; `0038` separate `CREATE INDEX ASYNC`; `0039`/`0040` DML-only static SQL, one statement per file, no `%`, `SELECT DISTINCT`, `jsonb_typeof` guards, `ON CONFLICT DO NOTHING`; 0039 extraction matches `validation.customer_party_ids` case by case (object party id only, else entry id, string non-empty, non-array → none); 0040 nearest own-ref ancestor ≤4 hops, guarded by `WHERE NOT EXISTS` existing rows. Migration bundle tests re-run: 13 passed (product-ordering, parity/counts 42/25/18/applied 42) and 11 passed (service-ordering, unchanged). |
| 7 | Logs and secrets | **Verified** | `git grep -nE "(api[_-]?key|secret|password|token)\s*[:=]"` on changed files returns only the pre-existing unchanged M2M/seed secret ARNs in `identity-stack.ts:524,641`; no new secret/env/IAM/KMS shown by `git diff`. `order_scope.customer_scope_for_reads` logs once with correlation id and action only (no keys); `policy.authorize` denial logs action/target/principal only; item deny logs no order payload; `record_denial` logs outcome/action/target; handler filter refusal logs action/target/principal; VP exception logged via `exc_info` (AWS client detail, not context map). Test suites assert refusal logs contain no order payload/customer keys/external ids. Runbook uses shell password variables only, no literal secrets. |
| 8 | Dependencies | **Verified** | `npm audit --omit=dev` → 0 vulnerabilities. `uvx pip-audit` on the frozen workspace lock export → 1 known pre-existing advisory (`pillow 13.0.0` CVE-2026-137940, transitive agent dependency; lockfiles unchanged by this change). No new dependency added. |
| 9 | Infra | **Verified** | `npm run synth --workspace @galaxy/infra` → exit 0; `AwsSolutionsChecks` (cdk-nag) clean, no findings, no acknowledgment changes (`infra/bin/galaxy.ts` unchanged). Diff touches only `infra/lib/identity-stack.ts` (five CfnPolicy entries + schema actions/entity types); no new env, IAM role/action, secret, queue, DLQ, scheduler, table, policy store, URL or Lambda; `GALAXY_VP_POLICY_STORE_ID`/`IsAuthorized` on `policyStoreArn` and audiences unchanged; stack tests 151 pass asserting `GALAXY_POLICY_FORCE_FAIL` absent and audiences/inventories unchanged. |
| 10 | Frontend | **Verified / N/A** | No `apps/**`, `packages/ui-kit/**` or component UI change in the diff; no token storage or `dangerouslySetInnerHTML` change; Portal `HierarchyPanel` unchanged. `packages/api-clients` regenerated only. |
| 11 | Tests and traceability | **Verified** | `factory/test-report.md` maps every scenario of the three spec deltas to passing tests; fresh runs in this checkout: `packages/py-common` order_scope+policy 90 pass; product-ordering scoping/projection/migrations/accept 232 pass and orders/relationships/cancellation 78 pass; service-ordering scoping/orders/router/repository 202 pass; root security scope 144 pass + product/service security 100 pass; contract scope 45 pass; identity-access assignments 8 pass; infra jest 151 pass. Cloud-gated dev suite (12 skipped) and live smoke remain Stage 11. |
| 12 | DSQL snapshot consistency | **Verified, wording bounded** | Each single/sub-resource read performs the load and effective-key lookup inside one `db.transaction` (`db.py:259-311`, one `conn.transaction()`), so both reads share one transaction; if the deployed engine ever exposed differing snapshots, the handler's decision still fails closed (a scoped caller is allowed only by the returned key set intersect assigned scope) and any concurrent PATCH/assignment race is bounded to one in-flight request (accepted residual T-26). No code change needed. |
| 13 | TM-01..TM-04 in code review | **Verified and closed** | TM-01: `_recopy_inheriting_revisions` (`orders.py:684-715`) decides inheritance from the stored payload (`validation.customer_party_ids(payload or {}) == []`), includes zero-row revisions, walks the full graph with a `visited` set and no depth cap; tests `test_tm01__*` (5) + projection unit TM-01 cases pass. TM-02: handler-side scope failure → 503 `PolicyServiceUnavailable` no audit (`order_scope.py:84-126`); authorize directory failure → `vp_failed` path, `request.unavailable` audit, 503 (`policy.py:384-399,445-508`); `record_denial` audit failure → `RuntimeError` contained 500 (`policy.py:219-266`); tests `test_tm02__*` pass. TM-03: reserved keys rejected before VP/audit (`policy.py:89-93,333-338`), dedicated keys overlay `extra_context` (`policy.py:409-421`); tests pass. TM-04: no `""` sentinel in fallback (`order_scope.py:128-198`), empty target set = one no-target call; `create_assignment` rejects empty customer key (`assignments.py:153`); seeded keys non-empty asserted; tests pass. |

## Checks performed (fresh, this checkout)

| Check | Result |
|---|---|
| `node .factory/node_modules/software-factory/bin/software-factory.mjs evidence digest scope-order-reads-to-assigned-customers` (before and after) | PASS — `9f1b9eddc9f59265edad149b2acfc37aa3d656d8d6049513a0a239ca701c3064` both times |
| `npx openspec validate scope-order-reads-to-assigned-customers --strict` | PASS |
| `uv run --directory packages/py-common pytest tests/test_order_scope.py tests/test_policy.py -q` | PASS — 90 passed |
| `uv run --directory services/product-ordering pytest tests/test_order_read_scoping.py tests/test_order_customer_projection.py tests/test_product_ordering_migrations.py tests/test_accept.py -q` | PASS — 232 passed |
| `uv run --directory services/product-ordering pytest tests/test_relationships.py tests/test_orders.py tests/test_cancellation.py -q` | PASS — 78 passed |
| `uv run --directory services/service-ordering pytest tests/test_order_read_scoping.py tests/test_orders.py tests/test_router.py tests/test_repository.py -q` | PASS — 202 passed; includes AST read-only guard |
| `uv run --directory services/identity-access pytest tests/test_assignments.py -q` | PASS — 8 passed |
| `uv run pytest tests/security/test_scope_order_reads_to_assigned_customers.py -q` | PASS — 144 passed |
| `uv run pytest tests/security/test_product_ordering_security.py tests/security/test_service_ordering_security.py -q` | PASS — 100 passed |
| `uv run pytest tests/contract/test_scope_order_reads_to_assigned_customers.py -q` | PASS — 45 passed |
| `uv run --directory infra/lambda/product-ordering-migrations pytest tests -q` / `service-ordering-migrations` | PASS — 13 passed / 11 passed |
| `npm test --workspace @galaxy/infra -- test/identity-stack.test.ts test/product-ordering-stack.test.ts test/service-ordering-stack.test.ts test/identity-access-stack.test.ts` | PASS — 4 suites / 151 tests |
| `npm run synth --workspace @galaxy/infra` | PASS — exit 0, cdk-nag clean (no findings) |
| `npm audit --omit=dev` | PASS — 0 vulnerabilities |
| `uvx pip-audit` on frozen workspace lock export | 1 pre-existing advisory (`pillow 13.0.0` CVE-2026-137940); no change-introduced finding |
| Static review: Cedar text vs design; SQL parameterization; reserved context keys; logs/error bodies; contract version/read-operation responses; lockfile diff; changed-path scope (no UI/agent/connector/webhook outbound additions) | PASS |

## Threat-model mitigations verified

**Yes** for every applicable STRIDE mitigation (T-1..T-20, T-24..T-28; T-21,
T-22, T-23 remain N/A — no callback/webhook, connector/simulator/outbound call,
or agent/MCP surface added). Details:

- **Access:** every product-order and service-order read route (8 operations)
  is authenticated handler-side as delivered (unchanged `tmf_handler`
  wiring) and now makes a fail-closed Verified Permissions decision on
  `readProductOrderData`/`readServiceOrderData` (`ProductOrderCollection`/
  `ProductOrder` and `ServiceOrderCollection`/`ServiceOrder`/
  `ServiceOrderDecomposition`). Scoped PMs and program managers (union via the
  unchanged `directory.customer_scope`) pass the collection gate and receive
  only orders whose projection customer keys intersect their assignments;
  direct/sub-resource reads get a second record decision with the order's
  effective keys (empty set for no-customer → deny 403 for scoped, allow for
  unrestricted). Mixed-role precedence matches in Cedar and in
  `is_customer_scoped`/`customer_scope_for_reads` (one definition). Clients
  are unscoped and allowed by the `orderReadClient` Client-only permit; the
  unchanged audience lists remain the registered-system boundary. `GET
  /auditRecord` authorization is untouched (`viewProductOrderData` on
  `ProductOrderAudit`, `orders.py:1133-1165`; PM 403; no M2M grant; tests
  pass). Success reads write no audit; denials/503 write one audit row with
  actor, target, outcome and correlation id.
- **Input handling:** boundary validation precedes every policy call
  (malformed path id → 404/400 with 0 VP calls and 0 order SQL); paging/state/
  fields/productOrderId validated; parameterized SQL only; no JSONata/
  template/eval/exec/unsafe deserialization added; no request value reaches
  `targetCustomers` (always read from `product_order_customer`); reserved
  decision-context keys rejected from `extra_context`; PATCH `relatedParty`
  mass-assignment guard and write authorization unchanged (only projection
  maintenance added in the same transaction); SSRF guard untouched (no
  outbound call added).
- **Secrets/data:** no new secret, env var, IAM role/action, SSM parameter or
  KMS key; no secret/PII/order data/customer key in logs, errors, events or
  stored state beyond the narrow `product_order_customer` projection ids
  (business identifiers) and existing audit rows; refusal bodies are TMF
  `Error` only with no count headers; error responses are correlated.
- **Infra/Cedar:** five additive permits and two schema actions in
  `identity-stack.ts` only; exact statements asserted; validation OFF;
  existing permits and policy-store posture unchanged; component stacks,
  audiences, IAM and `identity-access-stack.ts` unchanged; migration bundle
  parity; cdk-nag clean; no new resource or standing charge.

## Residual risks (accepted, recorded in the threat model §7)

1. Existence oracle by spec design (403 existing-out-of-scope vs 404 unknown
   for order/cancellation/decomposition ids); the `serviceOrder?productOrderId=`
   filter collapses both to the identical 403 (`service-ordering/orders.py:427-455`).
2. Unrestricted read for users holding none of the scoped roles (`catalogManager`,
   role-less users) — spec-mandated set.
3. Broad `orderReadClient` permit over the unchanged audiences — matches the
   pre-change auth-only posture; can be narrowed later without a contract change.
4. Shared DSQL cluster `DbConnectAdmin` has no table-level write separation;
   `service-ordering` read-only on `product_order_customer` enforced by code
   ownership and the AST guard test (`test_repository.py:880`).
5. No success-read audit (only denials/503 audited); delivered posture.
6. Portal `HierarchyPanel` limitation on a `relatedParty`-patched order.
7. Backfill bounds (static 4-hop inheritance backfill; >3,000-row chunking
   procedure; missed rows fail closed; runtime PATCH recopies the full graph).
8. Read-time scope timing: an in-flight read may reflect pre-commit scope for
   one request; assignment changes take effect on the next decision and role
   changes require a fresh token.
9. Policy-store validation OFF; real-Verified-Permissions `containsAny` and
   live dev counts/latency/smoke remain the Stage 11 operator gate
   (cloud-gated integration suite currently skipped); the fallback is a
   one-constant code switch and not deployed in the permits.
10. Existing non-order config reads (`/intakeRoutingRule*`,
    `/contractedValueValidationRule*`) remain authentication-only, unchanged
    and out of scope.
