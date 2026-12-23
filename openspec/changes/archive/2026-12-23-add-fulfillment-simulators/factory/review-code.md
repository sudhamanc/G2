# Code review: add-fulfillment-simulators

Verdict: **PASS** (7 findings — 4 minor, 3 nit; none blocking; all listed for follow-up)
Reviewer: code-reviewer · Date: 2026-12-16 · Scope: build commit `393b94ba` + fix commit
`6ba3aaec` (TEST-FS-1..5) + contracts `bc23c787` (`contracts/openapi/simulators/{cosmos,oso}.yaml`).
Inputs: `proposal.md`, `specs/simulators/spec.md` (10 requirements / 34 scenarios),
`design.md` (HLD + LLD), `tasks.md`, `factory/test-report.md` (PASS — its "pinned defects"
section is stale; TEST-FS-1..5 are fixed, reviewed here as fixed code),
`factory/threat-model.md` (M-1 carry-forward).

## Summary

The change delivers the shared `packages/fulfillment-core` engine (19 modules) plus the
`simulators/cosmos` and `simulators/oso` thin shells, exactly per design D1–D10 and the
LLD's module layout. The architecture is faithful: one engine parameterized by a
validated `VendorProfile`, two structurally identical shells, one conformance suite run
against both voices. The risk surface named in the dispatch was verified in code and by
re-running every suite:

- **Work-order acceptance** (`accept.py`): the pinned 9-step gate order is implemented
  (auth in the router; closed-schema validation → workType/relatedWorkRef → IDEM replay →
  counter + failureRate overlay → scenario gate → plan → `TransactWriteItems` → fast-lane
  enqueue → timeout hold/201). The `IDEM#` replay check sits before the counter increment —
  correct: a replay must never re-draw the failure-rate overlay or consume a second hold.
  Failed accepts never consume the key (no `IDEM#` write on any rejection path); the
  concurrent same-key loser replays the stored original (`TransactionCanceledException`
  handled).
- **Work-resource projection** (`history.py::project_fields`): the TEST-CPQ-1 convention is
  now enforced — each resource's `*_REQUIRED_FIELDS` tuples match the contracts'
  `required` lists exactly (verified against both YAMLs programmatically), and an
  all-whitespace `fields=` is treated as absent (TEST-FS-4).
- **Dispatcher / M-1 early-callback hardening** (`callback.py` steps 1–2): verified in code
  — the delivery path re-checks `callbackState == scheduled`, then `now >= callbackDueAtMs`
  (early message → `not-due`, **no POST**, work stays `scheduled`), then materializes a
  **terminal** status before POSTing (non-terminal → fail closed). Proven by sec
  `test_e1`/`test_e2`, CF `m1_early_message_no_post`, core `test_m1_early_message_performs_no_post`
  — all green in this review's runs. The two-lane delivery (SQS fast lane ≤ 900 s +
  `rate(1 minute)` backstop over GSI2) matches ADR-0021/design §5; the conditional delivery
  mark, attempt bound (5), suppression on null `callbackUrl` and send-time url_guard
  (fail closed) are all implemented as designed.
- **Determinism replay** (`test_determinism_replay.py`): reset → run → reset → run for all
  six scenarios under `demo-seed-1`, asserting recorded-field identity (work ids, per-site
  `finalOutcome`, materialized statuses, record set) at a pinned clock — never elapsed
  time. The demo-seed-1 partial-failure mix is pinned exactly (site-a/b completed,
  site-c failed). A grep test pins "no `random` module" across the package; the single
  `frac()` sha256 derivation is the only randomness.
- **Cosmos/OSO shells**: thin as designed (router/dispatcher/seed/seed_function/profile),
  profiles validated at import (progression starts `pending`, ends terminal, stays in the
  vocabulary, durations aligned), 6 Cosmos / 9 OSO seeded work types, get-or-create seed
  (a redeploy never wipes operator config), Delete is a no-op.
- **TEST-FS-1..5 fixes**: all five verified correct and complete —
  TEST-FS-1 `parameters` defaults `{}` (contract: non-nullable `type: object`);
  TEST-FS-2 required-field identity keys (tuples match both contracts' `required` lists);
  TEST-FS-3 `_accept` reads `get_correlation()` — the id `tmf_handler` activated before the
  core — so the recorded id equals the echoed header on the invalid-value path (verified
  against `galaxy_common/handler.py`'s resolve-first ordering); TEST-FS-4 whitespace
  `fields=` treated as absent; TEST-FS-5 sub-1e-128 `failureRate` normalized to 0.0
  (`_ddb_safe_rate` — boto3 `DYNAMODB_CONTEXT` Emin=-128 traps Underflow; functionally
  identical for the overlay). The ST108 exclusions are dropped and the suites are green
  without them.
- **Contract-hygiene posture**: closed Pydantic models on the accept boundary, TMF630
  conventions on the control surface (paging + `X-Total-Count`/`X-Result-Count`, TMF
  `Error`, `Idempotency-Key` required on commands, `X-Correlation-Id` echo with the
  no-`maxLength` substitution rule), vendor `{error:{code,reason}}` catalogue, system-prefixed
  operation ids, `apiKeyHeader` on the 4 vendor ops vs top-level `cognitoBearer` on control.
- **AGENTS.md §8**: typed everywhere (`mypy --strict` clean on all three packages), Pydantic
  v2 at the accept boundary, no `print`, no secrets in code/logs/records (sentinels only in
  tests; split-secret topology; no SM ARNs in payloads), correlation propagated end to end,
  parameterized DynamoDB expressions throughout (no DSQL in this change — N/A per design).

**Suites re-run in this review (all green, matching the test report):**
fulfillment-core 180 passed · cosmos shell 49 · oso shell 49 · contract 58 (both
simulators, Schemathesis with ST108 enabled) · security 72 passed + 1 skipped (the
group-7-stacks IAM-grant check) · `ruff check` + `ruff format --check` + `mypy --strict`
clean on all three packages.

**Scope note:** tasks 7.1/7.2 (the CDK stacks) are not yet delivered — a parallel-wave
devops task, outside this review's dispatch. The security suite's IAM-grant leg and the
deploy-gated suite (8.4) are correspondingly deferred; neither blocks this verdict.

## Findings

| Id | Severity | File:line | Owner | Board |
|---|---|---|---|---|
| RC-FS-1 | minor | `packages/fulfillment-core/src/fulfillment_core/router.py:286-292` (`_list` → `_query_enum`) | backend-developer | challenge posted |
| RC-FS-2 | minor | `packages/fulfillment-core/src/fulfillment_core/accept.py:516-539` (`cancel_work_order`) | backend-developer | challenge posted |
| RC-FS-3 | minor | `contracts/openapi/simulators/cosmos.yaml` + `oso.yaml` (scenarios/workTypes params) vs `router.py:360-390` | backend-developer | challenge posted |
| RC-FS-4 | minor | commit `6ba3aaec` (`tests/contract/test_appointment_flowback_contract.py`) | backend-developer / factory | challenge posted |
| RC-FS-5 | nit | `packages/fulfillment-core/src/fulfillment_core/models.py:87-117` | backend-developer | — |
| RC-FS-6 | nit | `packages/fulfillment-core/src/fulfillment_core/accept.py:599-612` | backend-developer | — |
| RC-FS-7 | nit | `packages/fulfillment-core/src/fulfillment_core/router.py:423-438, 145-153` | backend-developer | — |

### RC-FS-1 (minor) — vendor listing answers a TMF-shaped 400 on the vendor surface

`router.py::_list` (the vendor `GET /v1/workOrders` / `GET /v1/provisioningJobs`) validates
the `status` filter with `_query_enum`, which raises `TmfApiError` — so
`GET /v1/workOrders?status=bogus` answers **400 with the TMF `Error` body**
(`{"code":"400","reason":"InvalidInput",...}`; reproduced against the built router). Both
contracts declare `VendorBadRequest` (`{error:{code,reason}}`) for that operation's 400,
and design §17 is explicit: the vendor surface is "deliberately not TMF-shaped". The offset/limit
params correctly use `_int_param` (vendor-shaped); only the enum check leaks. Schemathesis
cannot catch it (the `status` parameter is enum-typed, so generated cases never draw an
invalid value, and `negative_data_rejection` is excluded). Why it matters: the spec's
"deployed endpoints match the published description" promise and the hub's error-shape
expectation (a live vendor would answer its own shape). Suggested fix: a vendor-shaped enum
check in `_list` (`VendorApiError.invalid_request(f"status must be one of: …")`), pinned by
an explicit contract test.

### RC-FS-2 (minor) — the cancellation body is not validated against its closed model

Both contracts declare the cancellation request closed (`additionalProperties: false`), and
`models.py` defines `WorkCancellationRequest` — but `accept.py::cancel_work_order` only
reads the ref field off the raw dict; unknown keys (and a wrong-typed `workOrderId`) are
silently accepted instead of a vendor 400. The accept path validates its closed `WorkRequest`
model; the cancel path does not. Why it matters: a hub mapping that sends a stray field
would succeed silently — the closed-body guarantee (threat-model T-14) holds on one vendor
command but not the other. Suggested fix: validate the cancel body with a profile-parameterized
closed model (the ref field name differs per voice — `workOrderId` vs `provisioningJobId` —
which is also RC-FS-5's root).

### RC-FS-3 (minor) — `fields=` accepted on scenarios/workTypes but undeclared in the contracts

The router passes `fields=` to `list_scenarios`, `list_worktypes` and `get_worktype` (and
can raise a TMF 400 for an unknown attribute), but neither contract declares a `fields`
parameter on those three operations — only `GET /config` and `GET /workRecords` declare it.
Design §1 intended allow-lists for "workTypes/scenarios — their listed fields". Why it
matters: an undeclared parameter with an undeclared 400 response is exactly the
contract/description drift the "live-system replacement promise" forbids. Suggested fix:
declare the `fields` parameter (and its allow-list) on the three operations in both
contracts, or drop the acceptance from the handlers.

### RC-FS-4 (minor) — fix commit carries an unrelated change's file

Commit `6ba3aaec` ("fix(fulfillment-simulators): TEST-FS-1..5 …") also adds
`tests/contract/test_appointment_flowback_contract.py` (323 lines, new file) — a test
artifact of the **add-appointment-flowback** change. AGENTS.md §8.8 calls for one commit
per task group; a parallel-wave file from another change landed in this change's fix
commit. No code impact on this change (the file is additive and belongs to another
change's test stage), but it makes this change's diff harder to audit and the factory
log's per-change attribution inaccurate. Suggested fix: none needed in code — recorded
for the factory's commit-hygiene process (the file stays; future fix commits should be
scoped to the change's paths).

### RC-FS-5 (nit) — `models.py` pins only one voice and is mostly unwired

`WorkResource` and `WorkCancellationRequest` hard-code `workOrderId`, so they cannot
represent the OSO voice (`provisioningJobId`) despite the module docstring claiming the
models "mirror … the two contracts exactly". In practice only `WorkRequest` is used at a
runtime boundary (accept); the rest are exercised only by their own unit tests (config
validation is hand-rolled in `config.py`). Suggested fix: parameterize the ref field via
the profile (folds into RC-FS-2's fix), or document the models as Cosmos-shaped pins and
generate/parameterize the OSO shape.

### RC-FS-6 (nit) — cancellation writes `IDEM#` after the cancel succeeds

`cancel_work_order` applies the conditional cancel first and writes the `IDEM#` record
afterwards. If that write fails (throttle/outage), a same-key retry finds no idempotency
record, re-materializes the now-`cancelled` work and answers 409 instead of the original
200 — a narrow window that violates the letter of "a re-sent request with the same key
returns the original work item" (no duplicate work is ever created, and the design's
guard-4 race semantics already answer 409 for a lost race). Suggested fix: write the
`IDEM#` record inside the same conditional update (or a transaction), or document the
409-on-retry as the accepted outcome of the failure window.

### RC-FS-7 (nit) — record-status filter accepts the other simulator's vocabulary; redundant double admin check

`router.py::_list_records` hard-codes the union of **both** status vocabularies plus
`rejected` — on OSO, `?status=received` is accepted and returns an empty 200 instead of a
TMF 400 (the per-profile vocabulary would be the tighter filter). Separately, every
control core calls `_require_admin()` although it is already wrapped in `_admin_guarded` —
harmless but redundant. Suggested fix: filter the status enum by `profile.status_vocabulary`
(+ `rejected`); drop the inner `_require_admin()` calls.

## What was done well

- The shared-engine/thin-shell architecture (D1) is implemented exactly as designed — the
  two shells differ only in the validated profile, and the 42-test conformance suite runs
  against both voices, so a diverging shell fails.
- The M-1 early-callback hardening is real, layered (dedupe guard → due-time re-check →
  terminal-materialization fail-closed) and proven at three levels (unit, conformance,
  security suite through the dispatcher's SQS entry shape).
- Determinism is by construction, not by testing alone: one sha256 derivation, deterministic
  ids, no `random` module (grep-pinned), and the replay suite asserts recorded-field
  identity at a pinned clock — including the exact demo-seed-1 fan-out mix.
- The TEST-FS-1..5 fixes are correct, complete and pinned by flipped contract-correct
  assertions; dropping the ST108 exclusions (and the suite staying green) is the right
  way to close them.
- Secrets discipline throughout: sentinel values only in tests, split-secret IAM topology
  designed per function, no SM ARNs in payloads/records, the callback secret read at
  delivery time and never logged.
- The contract suites are honest: every Schemathesis exclusion carries a documented,
  defensible reason, and the harness fakes mirror deployed behaviour (missing bearer →
  TMF 401 `MissingToken`; real url_guard with a fake resolver).

```handoff
status: PASS
change: add-fulfillment-simulators
stage: review-code
agent: code-reviewer
summary: The fulfillment-simulators build is a faithful implementation of the design — shared fulfillment-core engine + two thin shells, M-1 early-callback hardening verified in code and at three test levels, determinism by construction, and the TEST-FS-1..5 fixes confirmed correct against the contracts. All suites re-run green here (180/49/49/58/72+1skip; ruff + mypy --strict clean). Seven findings — 4 minor (vendor-surface TMF-400 leak on the listing filter, unvalidated closed cancel body, undeclared fields= on scenarios/workTypes, cross-change file in the fix commit) and 3 nits — none blocking; all posted/reported for backend-developer follow-up. Infra stacks (tasks 7.1/7.2) are a parallel-wave devops task outside this dispatch.
artifacts:
  - openspec/changes/add-fulfillment-simulators/factory/review-code.md
issues:
  - id: review-code-1
    severity: minor
    owner: backend-developer
    detail: RC-FS-1 — vendor GET /v1/workOrders|provisioningJobs answers a TMF-shaped 400 for an invalid status filter (router.py _list uses _query_enum); contracts declare VendorBadRequest and design §17 forbids TMF shapes on the vendor surface.
  - id: review-code-2
    severity: minor
    owner: backend-developer
    detail: RC-FS-2 — cancel_work_order does not validate the cancellation body against the closed WorkCancellationRequest model (contracts: additionalProperties false); unknown keys silently accepted.
  - id: review-code-3
    severity: minor
    owner: backend-developer
    detail: RC-FS-3 — fields= accepted by scenarios/workTypes/workTypes/{name} handlers but undeclared in both contracts (only config + workRecords declare it); unknown attribute yields an undeclared 400.
  - id: review-code-4
    severity: minor
    owner: backend-developer
    detail: RC-FS-4 — fix commit 6ba3aaec carries an unrelated add-appointment-flowback test file (tests/contract/test_appointment_flowback_contract.py); commit-hygiene/process note, no code impact.
questions:
next: factory
```
---

# Docs-review addendum (tasks 10.1-10.3, commit 4830d75e)

Verdict: **PASS** — reviewed 2026-12-19 · board thread m-2223 (tech-writer
review-request). Verification pass on the docs diff against the delivered
code; the build-stage verdict above stands.

Checked the five risky spots the review-request named:

1. **Accuracy against delivered code** — the 9-step accept gate order is
   implemented as documented (`accept.py` gates 1-9, `IDEM#` replay before the
   counter); the dispatcher's M-1 re-check is present (`callback.py` re-checks
   `now >= callbackDueAtMs` and materializes a terminal status before POSTing);
   the determinism pins exist (demo-seed-1 partial-failure 0.9856/0.8288/
   0.0371 — pinned in `tests/test_rng.py`, cited values match the README and
   `scenario.py` docstring); the control API + api-key auth match the contracts
   (13 operationIds per simulator = 4 vendor + 9 control); config bounds match
   (`fulfillment_core/config.py`: latency/hold 0-25000, failureRate 0-100,
   `_ddb_safe_rate` normalization); reset semantics match (`history.py`:
   callbackUrl preserved, only an explicit PUT null clears it).
2. **Demo step order** — every scenario leg resets FIRST then PUTs the config
   (verified in all 5 legs + the auth-failure demo); the reset-restores-
   seeded-config-except-callbackUrl semantics make this order necessary.
3. **Pending markers** — Part B is explicitly marked pending change-9 wiring
   and the deploy is pending; nothing is claimed delivered-and-deployed that
   is not.
4. **Runbook §3r/§5** — the secret names match the stack exactly
   (`galaxy/dev/<sys>-simulator/api-key` +
   `galaxy/dev/integration-hub/registry/<sys>/callback-hmac`,
   `fulfillment-simulator-stack.ts:107-108`); the split-secret grants table
   matches the TM-IS-01 topology (router role reads api-key only, dispatcher
   reads callback-hmac only, disjoint); the teardown entry is present.
5. **Deferred findings** — RC-FS-1..4 / SEC-FS-1 are NOT documented as fixed
   (grep confirms no mention in the READMEs/demo); the docs describe delivered
   behavior only.

Handoff: `stage: review-code`, `next: factory`.
