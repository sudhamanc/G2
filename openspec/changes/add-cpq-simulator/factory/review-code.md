# Code review: add-cpq-simulator

Verdict: **PASS** (re-review 2026-12-06 on `1264a80` — all four findings resolved; original review of `a79e085` returned CHANGES_REQUESTED with 1 major, 2 minor, 1 nit)
Reviewer: code-reviewer · Date: 2026-12-06 · git reviewed: `a79e085` → fixes `4933b96`, `9e4d8b3`, `4356168`, `e667f7e` · branch `change/add-cpq-simulator`
Inputs: `proposal.md`, `design.md` (HLD + LLD), `specs/simulators/spec.md` (8 requirements, 27 scenarios),
`contracts/openapi/simulators/cpq.yaml`, `simulators/cpq/`, `tests/stubs/order-intake/`,
`infra/lib/{cpq-simulator-stack,order-intake-stub-stack,component-identities-stack}.ts`, `infra/bin/galaxy.ts`,
`factory/test-report.md`, `factory/threat-model.md`, `docs/adr/0008`, AGENTS.md §8.

## Summary

*(Original review of `a79e085`; the defect and findings below were fixed and re-verified — see
Re-verification.)*

The implementation is a faithful, well-structured delivery of the design: the pure domain layer
(scenario scripts, seeded RNG, identity resolution, retry policy, budget guard, structural placeholder
substitution), the DynamoDB run-state store with the atomic counter, the 11-operation TMF630 control API
with the handler-side admin gate, the sync/async submission execution with injected failures and bounded
retries, the stub receiver with one idempotent handler for both entries, and the three infra stacks with
least-privilege IAM and documented cdk-nag suppressions. All three threat-model build requirements
(TM-CPQ-01 SSRF residuals, TM-CPQ-02 channel-target patterns, TM-CPQ-03 structural substitution) are
implemented as specified. Lint (`ruff`), types (`mypy --strict`), the unit/stub/contract/conformance/
security/determinism suites (226 + 13 + 36 + 20 tests) and `npx openspec validate add-cpq-simulator
--strict` all pass on re-run.

One correctness defect blocks: **filtered `GET /submissions` returns the oldest page first** — the
`ScanIndexForward` polarity is inverted in `store._query_entity`, contradicting the published contract
("newest first"), the design (§2a) and the unfiltered path. The fix is one line plus an ordering test.
Two minors (internal storage keys leaking into API responses; a token-exchange outage answering 500
instead of the error model's 503) and one nit (over-broad seed-role IAM) are listed for the same
owners.

## Findings

| Id | Severity | File:line | Owner | Board | Status |
|---|---|---|---|---|---|
| RC-1 | **major** | `simulators/cpq/src/cpq_simulator/store.py:321-331, 414-419` | backend-developer | m-0218 | **resolved** in `4933b96` |
| RC-2 | minor | `simulators/cpq/src/cpq_simulator/router.py:376-378, 479, 742-747` | backend-developer | m-0219 | **resolved** in `9e4d8b3` |
| RC-3 | minor | `simulators/cpq/src/cpq_simulator/m2m.py:54,84,87` · `target_client.py:166` · `router.py:836` | backend-developer | m-0220 | **resolved** in `4356168` |
| RC-4 | nit | `infra/lib/cpq-simulator-stack.ts:211-219` | devops-engineer | m-0221 | **resolved** in `e667f7e` |

## Re-verification (2026-12-06, git `1264a80`)

- **RC-1 — resolved (`4933b96`).** `store._query_entity` now maps `"ScanIndexForward": not newest_first`
  (DynamoDB `True` = ascending), with a docstring naming the polarity. Two ordering tests added:
  `test_store.py::test_filtered_listing_is_newest_first_too` (store level) and
  `test_history.py::test_filtered_collection_is_newest_first` (API level, `?status=` page order equals
  the unfiltered order restricted to matches, plus first/last-page paging assertions). **Independently
  verified the tests fail on the old code:** in a scratch worktree at `cb4a385` (pre-fix) with only the
  new test files checked out, both tests fail; both pass on the fixed code.
- **RC-2 — resolved (`9e4d8b3`).** New `_config_resource` projects GET/PUT `/config` and `/scenario`
  bodies onto the contract's `SimulatorConfig` fields; the `POST /submissions` 201 body now goes through
  the same `_submission_resource` projection as `GET /submissions/{id}` (and `location` uses the
  projected `href`). Tests: `test_config_bodies_carry_no_storage_keys` (asserts every config body is a
  subset of the contract fields, for GET, PUT /config and PUT /scenario) and
  `test_201_body_matches_the_get_representation` (no `pk`/`sk`/`entity`/`created_at`/`ttl`; 201 body
  equals the GET representation).
- **RC-3 — resolved (`4356168`).** `m2m.py` raises a dedicated `TokenUnavailableError` (a `RuntimeError`
  subclass; message still names only the exception type — never the request carrying the client secret)
  on missing config, token-endpoint HTTP failure and missing `access_token`. `_run_sync` catches it
  **before** `TargetCallError`, finalises the record as `failed` with a 503 `ServiceUnavailable` body and
  attempt-log entry, and raises `TmfApiError(TmfErrorKind.DOWNSTREAM_UNAVAILABLE)` → 503.
  `target_client.py` documents why the token provider stays outside its `try` (never swallowed as a
  retryable target failure). Test `test_token_exchange_outage_is_503_and_finalises_failed` asserts 503,
  `reason: ServiceUnavailable`, and the record finalised `failed` (never pending).
- **RC-4 — resolved (`e667f7e`).** The SeedFunction policy grant is now exactly
  `dynamodb:GetItem` + `dynamodb:PutItem` on the state table; the jest test asserts the narrowed grant
  and the absence of `UpdateItem`/`Query`. Stack jest suite: 20/20 pass.
- **Suites re-run on `1264a80`:** `uv run pytest simulators/cpq/tests tests/stubs/order-intake/tests -q`
  → **231 passed** (226 + 5 new regression tests); contract suite → **13 passed**; security suite →
  **36 passed**; `ruff check` + `mypy --strict` clean; infra jest 20/20.
- Board: replied in-thread to m-0218/m-0219/m-0220/m-0221 confirming each resolution and resolved them.
  No open threads addressed to code-reviewer remain.

### RC-1 (major) — filtered `GET /submissions` returns oldest-first

- **Where:** `store.py:331` — `_query_entity` wires `"ScanIndexForward": newest_first`; DynamoDB
  `ScanIndexForward=True` means **ascending** (oldest first). The filtered branch of
  `list_submissions` (`store.py:414-419`) calls `_query_entity("SUBMISSION", newest_first=True)`.
- **Problem:** any filtered query (`?status=`, `?scenario=`, `?channel=`, `?externalId=`) returns the
  oldest page first and pages `offset`/`limit` from the oldest end. Verified by probe on `a79e085`:
  three submissions — unfiltered list newest-first (correct, direct query with
  `ScanIndexForward=False` at `store.py:404-411`), filtered `?status=completed` oldest-first.
- **Why it matters:** contradicts the published contract (`SubmissionCollection`: "A page of
  submission records, newest first"), design §2a ("`ScanIndexForward = false` for newest-first") and
  the unfiltered path — the two list modes disagree. `test_history.py::test_collection_filters`
  asserts membership/counts only, so the suite misses it.
- **Fix:** invert the mapping (`"ScanIndexForward": not newest_first`) or invert at the call site;
  add a filtered-path ordering test asserting the page order matches the unfiltered order.
- **Owner:** backend-developer.

### RC-2 (minor) — internal DynamoDB keys leak into API responses

- **Where:** `router.py:376-378` (`_get_config`) and `router.py:479` (`_put_config`) return
  `store.get_config()` unfiltered; `router.py:742-747` (`_create_submission`) returns
  `store.get_submission()` unfiltered.
- **Problem:** `GET/PUT /config` bodies carry `pk`, `sk`, `entity`; the `POST /submissions` 201 body
  carries `pk`, `sk`, `entity`, `created_at`, `ttl` (verified by probe). The 201 representation of a
  submission therefore differs from the same resource's `GET /submissions/{id}` representation
  (filtered `_submission_resource`).
- **Why it matters:** the contract schemas are open (no `additionalProperties: false`), so this is not
  a schema violation, but the published description does not describe these fields, TMF630 resources
  carry `id`/`href`/`@type` — not storage keys — and it weakens the spec scenario "Deployed control
  API matches the published description".
- **Fix:** route the 201 body through `_submission_resource`; project the config body onto the
  contract's `SimulatorConfig` fields.
- **Owner:** backend-developer.

### RC-3 (minor) — M2M token-exchange failure answers 500; error model says 503

- **Where:** `m2m.py:54, 84, 87` raise `RuntimeError`; `target_client.py:166` calls the token provider
  outside its `try`; `router.py:836` catches only `TargetCallError`.
- **Problem:** a token-endpoint HTTP failure, a missing `access_token`, or missing M2M env config
  propagates as `RuntimeError` → `tmf_handler` maps it to **500 InternalServerError**
  (`galaxy_common/handler.py:279-298`). The design's Error model says "Store / dependency unavailable
  → **503 ServiceUnavailable**". Side effect: the exception escapes before finalisation, so the
  submission record (written `pending` before the first attempt) stays `pending` forever.
- **Fix:** catch the token/dependency failure in `_run_sync` (or wrap `get_token`) — finalise the
  record as `failed` and raise `TmfApiError(TmfErrorKind.DOWNSTREAM_UNAVAILABLE)` so the mapping is
  503.
- **Owner:** backend-developer.

### RC-4 (nit) — SeedFunction IAM grants verbs the seed path never uses

- **Where:** `infra/lib/cpq-simulator-stack.ts:211-219` grants `dynamodb:GetItem/PutItem/UpdateItem/Query`;
  the seed path (`seed.py::seed_all` → `put_*_if_absent`) uses only `GetItem` + conditional `PutItem`
  (the stack's own comment says "no GSI query").
- **Fix:** drop `UpdateItem` and `Query` from the seed role (least privilege, §8.6).
- **Owner:** devops-engineer.

## What was done well

- **Threat-model build requirements landed as specified:** TM-CPQ-01 — `url_guard.py` is https-only,
  rejects blocked ranges on IP literals **and** every resolved address, fails closed on resolution
  failure, and re-runs on every submission; `target_client.py` disables redirect following
  (`_NoRedirect`) so the M2M Bearer cannot be redirected. TM-CPQ-02 — the SQS/bus-ARN patterns are
  implemented exactly as the board thread asked. TM-CPQ-03 — substitution is structural (parsed tree)
  with boundary-bound identity values (`IDENTITY_RE`).
- **Determinism is real:** the seeded-RNG derivation matches design §3.2 verbatim; the determinism
  tests assert recorded fields, never wall-clock.
- **Idempotency discipline:** atomic counter (`if_not_exists + 1`, `ALL_NEW`), record-before-first-
  attempt, retries reuse the same `externalId`/`Idempotency-Key`, one idempotent handler for the
  stub's sync and async entries, two-layer control/target idempotency documented in the contract.
- **The TEST-CPQ-1/2 fixes are sound:** required-field tuples in `_select_fields` (platform
  convention), `_ddb_decimal` clamp via boto3's `DYNAMODB_CONTEXT`, strict `RetryPolicy` coercion —
  verified in-thread (m-0223).
- **Infra:** `SIMULATOR_REGISTRY` kept separate from the hub audience (D10), queue-scoped cross-stack
  SQS grant, documented cdk-nag suppressions with written reasons, fail-safe default config
  (`targetUrl` null → `TargetNotConfigured`).
- **Tests assert behaviour** (status, headers, recorded fields, dedupe outcomes), not implementation;
  coverage 94.7% / 92.1%; the contract-hygiene exclusions are documented with justification.

## Verification performed

- `npx openspec validate add-cpq-simulator --strict` — valid.
- `uv run pytest simulators/cpq/tests tests/stubs/order-intake/tests -q` — 226 passed.
- `uv run --with schemathesis pytest tests/contract/test_cpq_simulator_contract.py -q` — 13 passed.
- `uv run pytest tests/security/test_cpq_simulator_security.py -q` — 36 passed.
- `ruff check` + `mypy --strict` clean on both packages.
- Probes (moto, git `a79e085`) confirmed RC-1 (filtered ordering), RC-2 (response key leakage) and
  the contract's `SubmissionCreate`/`SimulatorConfig`/reset/seed shapes.

## Board

- Findings posted: m-0218 (RC-1), m-0219 (RC-2), m-0220 (RC-3), m-0221 (RC-4) — each addressed to
  its owner with file:line refs.
- Review-request threads answered: m-0202 → m-0222, m-0210 → m-0223.
- No open threads addressed to code-reviewer remain.

```handoff
status: PASS
change: add-cpq-simulator
stage: review-code
agent: code-reviewer
summary: Re-verified all four review findings on git 1264a80 and flipped the verdict to PASS. RC-1 (major, filtered GET /submissions oldest-first) fixed in 4933b96 — ScanIndexForward polarity inverted, and I independently confirmed the two new ordering tests fail on the pre-fix code (cb4a385 worktree) and pass now. RC-2 fixed in 9e4d8b3 (config and 201 bodies projected onto contract fields, 201 == GET representation), RC-3 fixed in 4356168 (TokenUnavailableError → record finalised failed + 503 ServiceUnavailable), RC-4 fixed in e667f7e (seed role narrowed to GetItem + PutItem, jest asserts it). Full suites green on re-run: 231 unit + 13 contract + 36 security + 20 infra jest; ruff/mypy --strict clean. Board threads m-0218/m-0219/m-0220/m-0221 answered in-thread and resolved.
artifacts:
  - openspec/changes/add-cpq-simulator/factory/review-code.md
issues: []
next: factory
```