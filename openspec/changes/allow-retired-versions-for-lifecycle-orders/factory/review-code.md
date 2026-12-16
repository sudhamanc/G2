# Code review: allow-retired-versions-for-lifecycle-orders

Reviewer: code-reviewer · Date: 2026-12-16 · Scope: build commit `6e352eba` + test commit `8deb5b0d` (+ this change's uncommitted contract edits in the shared tree)

## Verdict

**PASS** — no blocker or major findings. Three nits listed for follow-up (none
gating; all test-side polish). The change is a clean, surgical refinement of one
domain predicate at its single change point, exactly as designed, with
contract-conformant error bodies, one shared idempotent handler across
sync/async/revision entries, parameterized SQL only, and a thorough
behavior-asserting test suite (spot-checked green during this review).

## Summary

Reviewed the retired-versions implementation against the spec deltas
(product-ordering MODIFIED requirement + 12 scenarios, product-catalog ADDED +
MODIFIED requirements), design.md (HLD D1–D6, LLD §1–§13), the three touched
contracts and AGENTS.md §8.1/§8.2/§8.4/§8.5/§8.7.

**Per review-focus area:**

1. **Action-aware retired-version acceptance — correct.**
   `domain.validate_item_version` (domain.py:383) gained the required
   `action: str` kwarg and `_RETIRED_LIFECYCLE_ACTIONS = frozenset({"modify",
   "delete"})`; the decision table matches LLD §1 exactly: `active` passes any
   action; `retired` passes iff `modify`/`delete`; `retired` + `add`/`noChange`
   → 400 `InvalidInput` with the pinned message naming item, version id, state
   and reason; `draft`/`test` (and any other state) keep the delivered message
   **byte-identical** for every action. The state/action rule fires **before**
   the version-string check (pinned by
   `test_retired_new_sales_rejection_fires_before_the_version_string_check`).
   `validate_characteristics` is untouched, so retired versions' stored
   constraints still apply (PO-9). The single call site (accept.py:314, step-5
   all-items-before-any-write loop) passes `action=item.action` — the closed
   `ItemCreate.action` Literal (accept.py:133), so an unknown action never
   reaches the predicate. All-or-nothing, the revision path and the usage/outbox
   seams are inherited structurally; no other caller of the predicate exists
   (grep-verified).
2. **TMF630/contract conformance — confirmed in code, not just tests.** The
   code renders exactly the contract's `retiredNewSalesVersion` example message
   (`product-ordering.yaml:2324`): `{item_label} references product
   specification version '{id}' which is in state 'retired'; retired versions
   are not available for new sales (item action '{action}')` — and the
   `nonActiveVersion` draft branch is byte-identical to its example. The
   contract tests assert `result.body == example` against the **delivered
   router** through the WSGI harness (both examples), so the code — not only
   the test — is pinned to the contract. 400 bodies use the TMF `Error` shape
   (`code`/`reason`/`message`/`status`). No schema/operation change; the
   product-catalog contract states the reference rule in its single
   `info.description` sentence (committed at e46518ae).
3. **Idempotency + sync/async — one handler, idempotent re-rejection.**
   `accept_async` (accept.py:643) delegates to the same `_accept` core as the
   sync create handler (§8.2 satisfied). The new 400 is a `TmfApiError` with
   status 400 ∈ `PERMANENT_STATUSES`, so the delivered consumer path
   (consumer.py:149–161) logs `outcome=rejected-permanent` + the existing
   metric dimension, acks, never redelivers, DLQ untouched — no new metric or
   log field (LLD §11 confirmed). A failed command does not consume its
   idempotency key, and re-validation is deterministic: covered at unit level
   (two consumer runs + two direct `accept_async` rejections rendering the same
   body) and at dev-e2e level (SQS leg + deterministic re-send with the same
   key/externalId).
4. **DSQL — clean.** No new queries; the seed's `_INSERT_SPEC` /
   `_INSERT_CHARACTERISTIC` are parameterized with `ON CONFLICT DO NOTHING`
   (idempotent re-seed); the dev e2e's outbox query is parameterized. No
   migration, no schema change, no OCC hot spot (the acceptance transaction is
   byte-for-byte the delivered one).
5. **Code quality — clean.** Typed (`action: str`, mypy --strict src green per
   test report), Pydantic v2 Literal at the boundary, no `print`, thin handlers
   (the change adds one kwarg at one call site), docstrings/comments cite the
   design sections and threat-model TM-2/R-1. `SEVEN_SCENARIOS` →
   `SCENARIO_SCRIPTS` rename is complete (grep: no code references remain, only
   historical comments/docs).
6. **CPQ twelve-name enum — consistent across all six contract places +
   runtime.** The enum appears in exactly six places in `cpq.yaml` (ScenarioFilter
   param, SimulatorConfig.scenario, SimulatorConfigUpdate.scenario,
   ScenarioSelection.scenario, ScenarioDescriptor.name, SubmissionRecord.scenario)
   and
   `test_cpq_simulator__contract_scenario_enums__in_sync_with_the_code` asserts
   all six == `SCENARIO_NAMES` **and** that exactly six places exist (drift in
   either direction fails). Runtime: `validate_scenario_name`, the seed loop and
   the router lookup all follow `SCENARIO_SCRIPTS`; the five `retired-*` scripts
   carry the LLD §6.3 flags (revision pair `requiresRelatedOrderId: true`,
   deterministic injection) and are pinned by contract + seed tests.

**R-1 (retired+modify trusts the sender-declared action):** accepted residual
(factory m-1578); the #11 installed-base mitigation is in place (lifecycle
items must cite an existing active installed-base entry, enforced in the shared
`_accept` core per threat-model m-1668); full reference↔item binding is
deferred to change 12, gated before live-CPQ onboarding. Not re-raised here per
the handoff; the mitigation is verified present in the working tree.

**Shared-checkout observation (not a finding of this change):** this change's
`product-ordering.yaml` and `cpq.yaml` edits are uncommitted in the shared
working tree, interleaved with in-flight hunks of add-entity-audit-trail and
add-installed-base (tracked by red-flag m-1791 to the factory). The factory
must commit this change's hunks with the change (before archive) and keep the
`/auditRecord` Schemathesis exclusion's pinned removal condition.

## Findings

No blockers, no majors, no minors. Three nits (follow-up only, no code change
required to pass):

| Id | Severity | File:line | Finding | Suggested fix | Owner |
|---|---|---|---|---|---|
| RC-RV-1 | nit | `services/product-catalog/tests/test_pc1_retired_version_readable.py:46,78` | The PC-1 "full stored content unchanged" pin compares an explicit field list (`id/href/@type/name/description/familyName/version/characteristics`). A future read-response field that is content (not server-managed) would not be pinned as unchanged. | Compare the full read body minus an explicit allowlist of server-managed fields (`lifecycleStatus`, timestamps) instead of an allowlist of content fields — inverts the default so new content fields are pinned automatically. | test-engineer |
| RC-RV-2 | nit | `tests/integration/test_retired_versions_dev.py:716-731` | The PO-12 re-send leg re-sends over the **sync** channel. The spec scenario is channel-agnostic and the consumer double-run is covered at unit level, so coverage is complete — but an async-channel re-send would match the scenario more literally. | Optionally add one async re-send leg (same key/externalId over SQS → second `rejected-permanent` log, no order). | test-engineer |
| RC-RV-3 | nit | `tests/integration/test_retired_versions_dev.py:243-254` | `_consumer_function_name` uses a single un-paginated `list_functions()` page; with enough functions in the project the consumer could fall off the first page. Copied from the delivered dev-suite precedent (`test_product_ordering_dev.py:1708`), so consistent — but the precedent itself has the same limit. | Use the paginator (or a `FunctionName` prefix filter) in both suites when convenient. | test-engineer |

## What was done well

- **One change point, exactly as designed:** the whole behavioral delta is one
  kwarg + one decision table in the single domain predicate, with the call site
  passing the already-validated closed enum — sync, async and revisions inherit
  the rule with zero additional code, and the all-or-nothing semantics are
  structural rather than special-cased.
- **Byte-identity discipline:** the draft/test rejection message is pinned
  byte-for-byte against the unchanged contract example, and the new rejection
  is pinned against the new example at three levels (unit render, contract
  body-equality through the real router, dev e2e substrings).
- **Tests assert behavior, not implementation:** the domain matrix covers every
  state×action cell including the check-ordering edge (state rule before
  version-string check); rejection legs assert *nothing stored* (order, usage,
  outbox, publisher all empty); the mixed-order leg proves all-or-nothing; the
  revision legs prove the original is untouched via before/after snapshots.
- **Honest shared-checkout handling:** the `/auditRecord` exclusion and the
  stale `ps-1` re-pin are both pinned with reasons, removal conditions and
  board threads rather than silently worked around; the re-pin uses the seed
  module's constant (correct oracle) rather than a hard-coded UUID.
- **Seed data is deterministic and idempotent:** UUIDv5 ids derived identically
  in both modules with keep-in-sync comments, `ON CONFLICT DO NOTHING` /
  get-or-create, seeded `active` (retirement is the demo's transition, never
  the seed's) — and the CPQ contract test fails on enum drift in *either*
  direction, including a seventh enum place appearing.

## Board

- Findings: RC-RV-1/2/3 are nits — no board challenge/red-flag threads raised
  (nits do not gate; listed here for follow-up per the verdict rules).
- `m-1792` (test-engineer review-request, addressed to code-reviewer): replied
  in-thread with the per-risky-spot answers and the PASS verdict, then
  verified/closed is the raiser's job — replied and left for the raiser to
  close per raiser-closes.
- `m-1791` (red-flag to @factory, shared-checkout contract state): noted in
  this review's summary; no action owed by code-reviewer.