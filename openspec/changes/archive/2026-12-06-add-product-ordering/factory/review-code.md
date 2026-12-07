# Code review: add-product-ordering

- **Verdict: PASS** (no blockers, no majors — 4 minors + 3 nits listed for follow-up)
- Reviewer: code-reviewer · Date: 2026-12-06 · Branch `change/add-product-ordering` @ `a5642b8`
- Inputs: `proposal.md`, `design.md` (HLD+LLD), `specs/product-ordering/spec.md` (12 requirements,
  36 scenarios), `tasks.md`, `contracts/openapi/product-ordering.yaml`,
  `contracts/asyncapi/product-ordering.yaml`, `services/product-ordering/**`,
  `infra/lib/product-ordering-stack.ts` + the four additive stack entries,
  `factory/test-report.md`, `factory/threat-model.md`, ADR-0004/0009, AGENTS.md §8.
- Board: no threads were addressed to code-reviewer at start (`threads --open --to code-reviewer`
  empty). Open threads on my inputs were read and addressed: **m-0297** (DEF-PO-01) verified fixed
  in-thread (m-0310); **m-0280/m-0283** (CPQ simulator conformance) verified landed (`dce4e9e` —
  `build_product_order` no longer stamps `creationDate`, cancel body is exactly
  `{@type, productOrder, cancellationReason}`); **m-0281/m-0284** (design §12 wording) remains an
  open technical-designer follow-up, not code.

## Summary

The implementation is a faithful, well-structured build of the design. The dual-entry model is
real: one `accept.py` core feeds both the sync REST handler (wrapped in the delivered
principal-scoped `IdempotencyGateway`) and the SQS consumer (no gateway — `UNIQUE(external_id)` +
the required `externalId` attribute is the complete redelivery guard, TM-PO-02). The TMF622 state
machine, signal mapping, cancellation plan, PONR orthogonality, revision guards, catalog
validation (all-or-nothing, before any write), closed Pydantic payloads (`extra="forbid"`),
parameterized SQL with fixed condition literals, outbox-in-transaction event publication with
absorbed post-commit publish, fail-closed Cedar on every command, and the additive infra entries
all match design §1–§12 and the threat-model mitigations. Test evidence re-run during this review:
service unit suite **297 passed**, contract suite (Schemathesis) **59 passed** (DEF-PO-01 fixed),
security + 12-month suites **32 passed**, stack jest suite **25 passed**,
`npx openspec validate add-product-ordering --strict` **passes**. No blockers or majors found;
the findings below are minors and nits for follow-up.

## Verification performed

| Gate | Command | Result |
|---|---|---|
| OpenSpec strict | `npx openspec validate add-product-ordering --strict` | ✅ valid |
| Service unit suite | `uv run pytest services/product-ordering/tests -q` | ✅ 297 passed |
| Contract suite | `uv run --with schemathesis pytest tests/contract/test_product_ordering_contract.py -q` | ✅ 59 passed (ST103 clean) |
| Security + 12-month | `uv run pytest tests/security/test_product_ordering_security.py tests/integration/test_product_ordering_12month.py -q` | ✅ 32 passed |
| Infra stack tests | `cd infra && npx jest test/product-ordering-stack.test.ts` | ✅ 25 passed |
| Lint (per-workspace gate) | `cd services/product-ordering && uv run ruff check src tests` | ❌ 1 error (CR-PO-04) |
| Format (per-workspace gate) | `uv run ruff format --check src tests` | ❌ 1 file (CR-PO-04) |
| Types | `uv run mypy --strict src` | ✅ clean (15 files) |
| TODO/FIXME scan | `grep -rn TODO\|FIXME\|XXX\|HACK` over src/migrations/outbox/stack | ✅ none |

Notes on gates: the repo-root `uv run ruff check` invocation reports I001 errors for
**every** component (root `pyproject.toml` has no `[tool.ruff]` config; product-catalog and
event-hub fail identically) — a pre-existing repo artifact, not this change (board m-0305 reply).
The canonical per-workspace gate is what CR-PO-04 cites.

## Findings

### CR-PO-01 — minor — duplicate nested item-relationship entry in a create payload surfaces as 500, not 400
- **File:** `services/product-ordering/src/product_ordering/accept.py:336-359`, `:390-401`
- **Problem:** nested `productOrderItemRelationship` entries are inserted without an in-payload
  duplicate pre-check; a duplicate pair+type raises `psycopg.errors.UniqueViolation`, which
  escapes `work()` into the outer natural-key-collision handler. For a first submission with that
  `externalId` the original lookup returns `None` and the error is re-raised → TMF 500.
- **Why it matters:** a malformed-but-plausible payload should get a deterministic 400 naming the
  offender (design §11 error model); a 500 on caller input is contract drift and pollutes error
  metrics.
- **Fix:** pre-check duplicate `(item_id, related_item_id, relationshipType)` within the payload
  before the insert loop (mirror the standalone endpoint pattern), or catch `UniqueViolation`
  around `insert_item_relationship` inside `work()` and map to a 400; add a unit test.
- **Owner:** backend-developer · **Board:** m-0302

### CR-PO-02 — minor — concurrent duplicate item-relationship create returns 500 instead of the documented 409 `AlreadyProcessed`
- **File:** `services/product-ordering/src/product_ordering/relationships.py:188-210`
- **Problem:** the same-pair+type pre-check scans loaded relationships; two concurrent creates
  (different idempotency keys) both pass it, and the loser hits `uq_product_order_item_rel` —
  the `UniqueViolation` propagates unmapped → 500. Design §11 documents 409 `AlreadyProcessed`.
- **Why it matters:** the documented status is what clients code against; a race turning 409 into
  500 is a narrow contract drift.
- **Fix:** wrap the insert in `except psycopg.errors.UniqueViolation` →
  `TmfApiError(STATE_CONFLICT, reason="AlreadyProcessed")`; add a race unit test.
- **Owner:** backend-developer · **Board:** m-0303

### CR-PO-03 — minor — the item-relationship 201/list `href` points at a URL the router answers 404
- **File:** `contracts/openapi/product-ordering.yaml:811`, `:870`;
  `services/product-ordering/src/product_ordering/relationships.py:98-101`;
  `services/product-ordering/src/product_ordering/router.py:119-131`
- **Problem:** the contract examples and the code build
  `.../productOrder/{id}/productOrderItemRelationship/{relationshipId}`, but no GET operation
  exists for that path and the router matches only `len(rest)==2` → TMF 404. The delivered
  resource `href` is not dereferenceable, against the TMF630 convention the contract itself
  advertises.
- **Why it matters:** contract-first (AGENTS.md §8.1) — an `href` a client can GET must either be
  served or not promised. Retrieval itself works via the list operation (either-side filter), so
  this is cosmetic-to-conformance, not functional.
- **Fix:** either add a `getProductOrderItemRelationship` GET operation + route, or change the
  examples and `relationship_to_resource` to the collection URL. Contract and code move together.
- **Owner:** technical-designer (contract) with backend-developer (router/handler if option a) ·
  **Board:** m-0304

### CR-PO-04 — minor — lint/format gate red on the new transport test (must land before archive)
- **File:** `services/product-ordering/tests/test_catalog_transport.py:30` (RUF100), `:83` (format)
- **Problem:** under the canonical per-workspace gate, `ruff check` reports an unused
  `# noqa: N802` directive and `ruff format --check` would reformat the file. The file landed in
  `cdbb5ef` after the build gates ran, so the regression slipped through.
- **Why it matters:** AGENTS.md §8.7 DoD item 3 requires lint to pass for the change to be done;
  a red gate blocks archive.
- **Fix:** `uv run ruff check --fix tests/test_catalog_transport.py && uv run ruff format tests/test_catalog_transport.py`,
  then re-confirm both gates.
- **Owner:** test-engineer · **Board:** m-0305 (+ correction reply m-0306)

### CR-PO-05 — nit — `update_product_order` docstring states a validation order the code does not follow
- **File:** `services/product-ordering/src/product_ordering/orders.py:451-453` vs `:463-490`
- **Problem:** docstring says closed-payload validation (400) precedes the state guard (409); the
  code applies the state guard first, so patching a final-state order with an invalid payload
  returns 409, not the 400 the docstring promises. Both orders are defensible; doc and code must
  agree.
- **Fix:** reorder the code or correct the docstring. **Owner:** backend-developer · **Board:** m-0307

### CR-PO-06 — nit — stack comments say "forward-caller-token" catalog reads; D4/ADR-0009 (and the code) use the component's own M2M token
- **File:** `infra/lib/product-ordering-stack.ts:79`, `:242`
- **Problem:** comments contradict the design decision they cite (ADR-0005 forward-caller pattern
  was explicitly rejected for this path). Implementation is correct; wording is wrong.
- **Fix:** reword to "the component's own M2M token (D4/ADR-0009 — catalog reads are auth-only)".
- **Owner:** devops-engineer · **Board:** m-0308

### CR-PO-07 — nit — cross-module use of private helpers `orders._authorize` / `orders._validation_error`
- **File:** `services/product-ordering/src/product_ordering/orders.py:234`, `:425`; call sites in
  `accept.py:211,483`, `cancellation.py:107,110`, `reports.py:96,107`, `relationships.py:137,148`
- **Problem:** underscore-private helpers are de-facto shared API across four modules (the
  `_authorize` call is the fail-closed Cedar gate, D12). The private prefix misleads readers.
- **Fix:** promote to public names or move to a small shared module; behavior identical.
- **Owner:** backend-developer · **Board:** m-0309

## What was done well

- **One accept core, two entries** — the sync/async "one idempotent handler" requirement is
  structurally true, not bolted on: `accept_async` and `create_handler` share `_accept`, and the
  async dedupe story (required `externalId` attribute + `UNIQUE(external_id)`) is airtight and
  documented (TM-PO-02).
- **Domain purity** — `domain.py` is I/O-free with the full transition map, signal mapping,
  cancellation plan and classification predicate; every rule is unit-testable and the tests read
  as behavior assertions (36/36 scenario traceability in the test report holds up on spot-check).
- **SQL discipline** — fixed statement literals, bound parameters everywhere, `fields=` as
  post-query projection, fixed-condition dict for PATCH `SET` clauses, conditional outbox
  publish update; the T-7 injection tests pin it.
- **Security posture honored** — closed payloads on create/cancel/report/relationship, mass-
  assignment keys rejected naming the key, fail-closed Cedar on every command with reads
  auth-only, secret confined to Secrets Manager with scoped `GetSecretValue` on both functions
  (TM-PO-01), queue-policy-as-boundary documented for the async entry (T-17/AR-1), no SSRF
  surface (fixed catalog/hub URLs, UUID-canonicalized path ids).
- **12-month rule is structural** — no TTL/expiry column anywhere, proven by a schema-assertion
  test plus aged-order read-back legs.
- **Infra is additive and least-privilege** — the four additive entries land exactly where the
  migration plan says; the scoped cross-stack `SendMessage` grant (never a wildcard), the
  consumer env split, the documented cdk-nag acknowledgments and the deploy-time-token Cedar
  interpolations all match design §8.
- **Honest test process** — DEF-PO-01 was reported, not worked around (no xfail/exclusion), and
  is now fixed and verified (m-0310); the CPQ simulator conformance fix (m-0283 Option A) landed
  with regression assertions.

## Verdict rationale

No blocker or major findings: every spec requirement (12 requirements / 36 scenarios) is
implemented as designed and covered by passing tests; contracts match behaviour (DEF-PO-01 fixed
and re-verified); architecture rules (AGENTS.md §8) hold — parameterized SQL, layered retry
ownership, idempotent dual entry, secrets hygiene, least-privilege IAM. The four minors are
edge-case error-status mappings, one non-dereferenceable href, and a lint-gate regression; the
three nits are wording/maintainability. Per the verdict rules, minors and nits do not block:
**PASS**, with the findings listed above as follow-ups (CR-PO-04 should land before archive since
the DoD requires a green lint gate).

```handoff
status: PASS
change: add-product-ordering
stage: review-code
agent: code-reviewer
summary: Reviewed add-product-ordering against its specs, design, contracts and AGENTS.md §8. All 36 spec scenarios are implemented as designed with passing tests (unit 297, contract/Schemathesis 59, security+12-month 32, stack jest 25 re-run during review); DEF-PO-01 verified fixed in-thread. No blockers or majors: 4 minors (duplicate-nested-relationship 500, concurrent-duplicate-relationship 500-vs-409, non-dereferenceable relationship href, lint/format regression in the new transport test) and 3 nits, all posted to the board addressed to owners. openspec validate --strict passes.
artifacts:
  - openspec/changes/add-product-ordering/factory/review-code.md
issues:
  - id: review-code-1
    severity: minor
    owner: backend-developer
    detail: CR-PO-01 — duplicate nested item-relationship entry in a create payload surfaces as 500 instead of 400 (accept.py:336-359, :390-401); board m-0302
  - id: review-code-2
    severity: minor
    owner: backend-developer
    detail: CR-PO-02 — concurrent duplicate item-relationship create returns 500 instead of the documented 409 AlreadyProcessed (relationships.py:188-210); board m-0303
  - id: review-code-3
    severity: minor
    owner: technical-designer
    detail: CR-PO-03 — item-relationship 201/list href points at a URL the router answers 404; contract and code must move together (product-ordering.yaml:811,870; relationships.py:98-101; router.py:119-131); board m-0304
  - id: review-code-4
    severity: minor
    owner: test-engineer
    detail: CR-PO-04 — ruff check (RUF100) + ruff format fail on tests/test_catalog_transport.py:30,83; DoD lint gate red until fixed; board m-0305
  - id: review-code-5
    severity: minor
    owner: backend-developer
    detail: CR-PO-05 (nit) — update_product_order docstring validation order does not match the code (orders.py:451-453 vs :463-490); board m-0307
  - id: review-code-6
    severity: minor
    owner: devops-engineer
    detail: CR-PO-06 (nit) — product-ordering-stack.ts:79,242 comments say "forward-caller-token"; D4/ADR-0009 and the code use the component's own M2M token; board m-0308
  - id: review-code-7
    severity: minor
    owner: backend-developer
    detail: CR-PO-07 (nit) — cross-module use of private helpers orders._authorize / orders._validation_error (orders.py:234,425); board m-0309
next: factory
```