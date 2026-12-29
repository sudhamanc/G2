# Code review: add-appointment-flowback

Verdict: **PASS** (fresh full re-review at the post-merge digest; no blocker or
major finding; the eight advisory minor/nit items RC-A1..RC-A8 remain accurate
and are listed for follow-up)
Reviewer: code-reviewer · 2026-12-28 · full re-review of the change on branch
`change/add-appointment-flowback` at HEAD `03d4002e` (after merge `9ac002b8`
brought `main`'s `3d768a93` perf + `04985684` roadmap-Writes into the branch).
This report supersedes the 2026-12-28 PASS at digest `23fdcfb7…57d7`; the
change's own artifacts are byte-identical (see Scope verification) and every
gate the verdict relies on was re-run fresh in this review.

Implementation digest: `18cbe00044cad5ecd2964455880a9e26f1e4e2d7fe2dd278f7fdec874ebf21cd`
(`evidence digest add-appointment-flowback` run before this review and again
after this report was written — identical; no implementation change during
verification)
Test receipt: `6f0eec3b-4f9e-4958-87e4-5d3cc72f3059:1` (factory/test-report.md
PASS, refreshed this re-test at this digest; validation receipt
`6167c3f4-fa15-4493-b743-5437509c601e:1`)

Inputs: proposal.md, specs/integration-hub/spec.md (3 requirements / 8
scenarios), specs/project-management/spec.md (5 requirements / 14 scenarios,
including the landed "Native mutations of externally sourced appointments are
refused" + 3 scenarios), design.md (HLD + LLD, D1–D12),
contracts/openapi/{integration-hub,project-management}.yaml,
contracts/asyncapi/integration-hub.yaml, tasks.md, factory/test-report.md
(refreshed at this digest), factory/threat-model.md, and the code/tests.
Board: m-4287 (test-engineer review-request — answered with this verdict);
m-4007 is the superseded earlier request (noted, no separate reply); prior
findings m-2207/m-2204 (RC-1/RC-2) and m-2934/m-3124 verified closed; advisory
threads m-3306..m-3313 (RC-A1..RC-A8) remain open as non-actionable messages.

---

## Scope verification (why this re-review is a re-verification, not a re-review of new code)

The merge `9ac002b8` moved the implementation digest from `23fdcfb7…57d7` to
`18cbe000…f21cd`. Isolating what the merge brought from `main`
(`git diff 9ac002b8^1 9ac002b8`) and what the change itself delivered
(`git diff $(git merge-base HEAD main)..HEAD`):

- **The change's own artifacts are unchanged.** Every file the change
  delivered — `contracts/{openapi,asyncapi}/integration-hub.yaml`,
  `contracts/openapi/project-management.yaml`,
  `services/integration-hub/src/integration_hub/{notifications,registry}.py`,
  `services/integration-hub/tests/{test_notifications,test_registry}.py`,
  `services/project-management/tests/test_appointment_flowback_guard.py`,
  `tests/integration/test_appointment_flowback_dev.py`, the PM flowback
  sources/migrations, `docs/demo|runbooks`, the change's specs/design/tasks and
  the main-spec updates — is byte-identical between the prior review HEAD
  (`af57156a`) and HEAD (`03d4002e`); `git diff af57156a..HEAD` over the
  change's scope paths lists only factory records
  (`factory/{log,test-report,review-code,review-security}.md`) plus the
  merge's `main`-side files below.
- **The merge brought `main`-side changes only**, from `3d768a93` (perf) and
  `04985684` (roadmap Writes): factory/board/roadmap/docs files,
  `apps/*/vitest.config.ts` + `project-portal/src/test/helpers.tsx`,
  `packages/{fulfillment-core,ui-kit}` test config, `infra/*` build config,
  `scripts/*`, and — inside the two service directories this change touches —
  `main`'s own perf/test-infra edits: `integration_hub/health.py`
  (parallel health checks via a bounded `ThreadPoolExecutor`, order-preserving
  `zip(..., strict=True)`), session-scoped-moto refactors of the hub and PM
  `conftest.py` / `test_correlation_ratelimit.py` / `test_document_storage.py`,
  and other services' conftests. **None of these is a change artifact**; they
  are `main`'s committed work, and the fresh gate runs below (383 hub + 790 PM
  tests on the new conftests) cover their interaction with this change's tests.
- Working tree vs HEAD: `.opencode/agents/*` (factory role files),
  `factory/log.md`, `factory/test-report.md` (the refreshed re-test report) and
  new board messages — outside the change's production scope. The refreshed
  test-report.md is the only in-scope file that moved, exactly as the handoff
  states.
- Spot-checked against the prior review's claims in the current tree: RC-1
  closed `Participant`/`Place` models with `extra="forbid"`
  (`notifications.py:111,122,148`); RC-2 `require_prefix` on
  `_check_mapping_ref` with `require_prefix=True` for the inbound declaration
  (`registry.py:337-362,629`); the D8 external guard 409 `StateConflict`
  (`appointments.py` module docstring + guard, pinned by the guard suite in
  the 790); the delivered PM migration set `0115–0122` including
  `0122_backfill_project_appointment_source.sql` (directory listing).

The prior full review's whole-change verification (hub ingress, PM flowback,
D8 guard, migrations, infra, contracts/TMF/standards) therefore stands; this
review re-ran the gates below against the current digest to confirm.

---

## Gates re-run during this review (all green, fresh at digest 18cbe000)

| Check | Command | Result |
|---|---|---|
| integration-hub lint | `uv run ruff check .` + `uv run ruff format --check .` | clean (45 files formatted) |
| integration-hub types | `uv run mypy --strict src` | Success: 0 issues in 20 source files |
| integration-hub tests | `uv run pytest -q --cov=integration_hub` | **383 passed**, 0 failed, 83% coverage, 1 warning (pre-existing `galaxy_common.testing` TEST-ONLY import notice, not change-introduced) |
| project-management lint | `uv run ruff check .` + `uv run ruff format --check .` | clean (79 files formatted) |
| project-management types | `uv run mypy --strict src` | Success: 0 issues in 33 source files |
| project-management tests | `uv run pytest -q --cov=project_management` | **790 passed**, 0 failed, 87% coverage, 162 warnings (RC-A8) |
| py-common lint/types/tests | `uv run ruff check .`; `uv run ruff format --check .`; `uv run mypy --strict src`; `uv run pytest -q --cov=galaxy_common` | clean (39 files formatted); 0 issues in 17 files; **437 passed**, 94% coverage |
| flowback contract | `uv run --with schemathesis pytest tests/contract/test_appointment_flowback_contract.py -q` | **11 passed** |
| hub contract | `uv run --with schemathesis pytest tests/contract/test_integration_hub_contract.py -q` | **90 passed** |
| PM contract | `uv run --with schemathesis pytest tests/contract/test_project_management_contract.py -q` | **193 passed / 9 xfailed / 3 xpassed / 0 failed** |
| PM appointment legs | same, `-k "appointment or Appointment"` | **25 passed** |
| dev suite collection | `uv run pytest tests/integration/test_appointment_flowback_dev.py -q` | **7 skipped** (deploy-gated `@pytest.mark.cloud`) |
| OpenAPI lint | `npx --yes @redocly/cli lint contracts/openapi/{integration-hub,project-management}.yaml` | valid, exit 0 (2 pre-existing `projectAcceptance` patch/delete warnings — parallel cluster, not flowback) |
| AsyncAPI lint | `npx --yes @asyncapi/cli validate contracts/asyncapi/integration-hub.yaml` | valid: 0 errors / 0 warnings / 1 info |
| OpenSpec strict | `npx openspec validate add-appointment-flowback --strict` | valid |
| Evidence digest | `evidence digest add-appointment-flowback` before/after | identical `18cbe000…f21cd` |

Not re-executed here (unchanged since the prior PASS, reported by the test
stage): the deploy-gated dev legs themselves (7 legs run at task 11.1 after
the human-approved deploy) and the infra jest suites. The 162 PM warnings and
the 2 redocly warnings are the pre-existing items recorded under RC-A8 and the
test report's out-of-scope note respectively.

---

## Whole-change verification (carried from the prior full review, re-confirmed)

- **Hub ingress:** `POST /notifications/{systemId}` → one shared
  `verify_inbound` auth, 256 KB bound before evaluation, no-cache active
  mapping resolution, closed `NotificationMapped` with closed
  `Participant`/`Place`; accept transaction writes the `hub_outbox` row and
  links `hub_notification.event_id`; dedupe-hit republishes an unpublished row
  once and acks `200 duplicate`; post-commit publish failure → `503`; envelope
  `source = urn:galaxy:integration-hub`, `subject = externalRef`, extensions
  `systemid`/`externalid`/`correlationid`, no `orderid`.
- **PM flowback:** pure `flowback.apply_notification` transition policy
  (forward-only, confirmed reschedule bound, terminal refusal, no-op, closed
  reason set); consumer claims on `eventId` before side effects, resolves
  project/site in-transaction, matches on `(source_system_id,
  source_external_ref)`, writes the announcement in the same transaction with
  the inbound correlation id carried; rejected flowbacks and applied
  reschedules publish nothing.
- **D8 guard:** `appointments.patch_appointment` refuses `source == "external"`
  after `_authorize_manage` and before any transaction, 409 `StateConflict`
  naming system + external reference; migrates nothing, publishes nothing;
  native path unchanged; readOnly source fields rejected by the closed patch
  model (tm-3).
- **Migrations:** hub 0016–0023 and PM 0115–0122 follow the DSQL rules —
  parameterized DDL, `CREATE INDEX ASYNC`, no `CREATE TYPE`, `text` + CHECK,
  drop/recreate/async-validate CHECK widening, nullable `ADD COLUMN` (0115)
  plus the idempotent DML backfill (0122) and explicit `'native'` on native
  inserts; infra bundles byte-identical.
- **Infra:** additive publisher identity + Cedar `publishEvent` permit bound to
  `sourceComponent == "integration-hub"`, `GALAXY_OUTBOX_TABLES += hub_outbox`,
  flowback queue + DLQ (`maxReceiveCount` 5) + consumer role least privilege,
  second idempotent hub-registration CR; no new stack, us-east-2 only.
- **Contracts/TMF/standards:** additive surfaces match the applied contracts;
  TMF `Error` on every failure; `NotificationResponse` enum; readOnly source
  fields; parameterized SQL; secrets only in Secrets Manager; structured logs
  with correlation ids; thin handlers; no `print`; `mypy --strict` clean;
  generated code not hand-edited.

---

## Findings

### Resolved (verified closed in the prior review; re-confirmed present)

| id | Severity | Finding | Resolution | Owner | Board |
|---|---|---|---|---|---|
| RC-1 | nit (resolved) | Hub ingress accepted malformed participant/place while the PM consumer rejected it downstream. | Closed `Participant`/`Place` models + `exclude_none` dump (`notifications.py:104-126,277-281`); asyncapi/design reconciled; rejection + positive-shape tests green in the 383. | backend-developer | m-2207 closed |
| RC-2 | nit (resolved) | Bare `inbound.notification.mapping` ref could resolve another system's mapping id. | `require_prefix` (`registry.py:337-362,629`); create + PATCH tests, forward-looking prefixed, wrong-direction/owner and operation-ref tests green in the 383. | backend-developer | m-2204 closed |

### Advisory findings (minor/nit — PASS allowed without a code fix; all re-verified still accurate this review)

| id | Severity | Finding | file:line | Owner | Disposition |
|---|---|---|---|---|---|
| RC-A1 | minor | Proposal still states the Project Portal "already lists appointments" and is "the single PM view"; the Portal has no appointment code (roadmap #22 planned) and the delivered single view is the project-management appointment list API. `design.md:1459` echoes the claim. Wording only. | `proposal.md:32`, `:51`; `design.md:1459` | product-analyst | advisory (m-3306) |
| RC-A2 | minor | Merged-spec precedence unstated: the delivered "Appointment lifecycle follows TMF646" requirement has no source qualifier while the ADDED external-lifecycle and refusal requirements apply to external records. Implementation correctly branches on `source` (D7/D8, ADR-0031). Add one scoping sentence before archive. | `specs/project-management/spec.md:36-38`, `:86-88` | product-analyst | advisory (m-3307) |
| RC-A3 | minor | "Each applied external appointment change SHALL publish exactly one event" opens a reschedule-publishes-an-event reading, while D9, `test_applied_reschedule_publishes_nothing` and the demo state applied reschedules publish nothing. Implementation matches D9. Tighten before archive. | `specs/project-management/spec.md:66` | product-analyst | advisory (m-3308) |
| RC-A4 | minor | "Unresolvable flowback notifications are rejected and audited" requires a "4xx TMF-shaped error" on an event-consumer path with no HTTP responder. D10 records the delivered reading (TMF-Error-shaped code/reason stored in `project_flowback_rejection` + logs). Reword for the async path. | `specs/project-management/spec.md:29-34` | product-analyst | advisory (m-3309) |
| RC-A5 | minor | Design LLD data model is stale after the DSQL-compatibility fix: still shows 0115 as `NOT NULL DEFAULT 'native'` with "no data backfill" and lists seven PM migrations `0115–0121`. Delivered: nullable 0115 + idempotent 0122 backfill, explicit `'native'` on native inserts, 8-file set. Behavior correct; update the LLD. | `design.md:1007-1023`, `:1088`, `:1092`, `:342`, `:1580` | technical-designer | advisory (m-3310) |
| RC-A6 | minor | Task 3.1 still says "(0115, DEFAULT 'native' backfills)" and its `[files:]` list omits `0122_backfill_project_appointment_source.sql`. | `tasks.md:47` | delivery-planner | advisory (m-3311) |
| RC-A7 | nit | Docs cite the PM migration set as `0115–0121` and "DEFAULT `native` backfills"; delivered is `0115–0122` with the explicit backfill. | `docs/demo/add-appointment-flowback.md:39`, `docs/runbooks/appointment-flowback.md:28`, `services/project-management/README.md:259`, `:806` | tech-writer | advisory (m-3312) |
| RC-A8 | nit | PM test run emits 162 warnings (re-confirmed this review): `PowertoolsUserWarning: Dimension 'outcome'/'entry' … has already been added` from the module-level `Metrics` instance re-adding dimensions per invocation (`flowback_consumer.py:706-777`), matching the delivered consumer pattern; behavior unaffected. Clear dimensions per invocation or record the noise in the test report. | `services/project-management/src/project_management/flowback_consumer.py:706-777` | backend-developer | advisory (m-3313) |

None of the advisory items affects an implemented behavior or a spec scenario;
each is a wording/inventory/observability-noise follow-up already posted on the
board as non-actionable messages (m-3306..m-3313). They are not re-posted this
review because they remain accurate and are already on the board.

---

## What was done well

- **Reuse over duplication:** one shared `verify_inbound`, the delivered
  JSONata/outbox/consumer/writer machinery, and the verbatim-shaped `m2m.py` —
  no second auth path, no envelope drift.
- **RC-1/RC-2 fixes are exact and test-first:** closed `Participant`/`Place`
  mirroring the PM consumer field-for-field; the prefixed-ref check scoped to
  `inbound.notification.mapping`; both pinned by named tests.
- **D8 guard and its tests:** refusal after the Cedar decision and before any
  transaction, naming system + reference, asserting observable state (409 body,
  unchanged row, zero events) including the native control case.
- **Pure flowback policy** (`flowback.py`) with a row-for-row transition table
  and closed reason set.
- **Idempotency story:** hub dedupe triple in one transaction with the outbox;
  consumer eventId claim + match backstop + unique index; rejected flowbacks
  and reschedules publish nothing.
- **Migration discipline:** DSQL-compatible nullable ADD COLUMN + idempotent
  backfill, drop/recreate/async-validate CHECK widenings, byte-identical infra
  bundles, allocated-range numbering.
- **Clean merge hygiene:** the `main` merges left this change's own artifacts
  untouched; the digest move is fully accounted for by factory/roadmap/board
  files and `main`-side perf/test-infra edits outside the change's scope.

---

## Verdict

**PASS.** The change's production code, contracts, specs, design, tasks, docs
and tests are exactly the content verified at `4cb15f09…2d1b` and re-verified
at `23fdcfb7…57d7`; the digest move to `18cbe000…f21cd` comes solely from
factory/roadmap/board files and `main`-side perf/test-infra edits outside this
change's scope. Every gate the verdict relies on was re-run fresh at this
digest and is green; the refreshed test receipt
`6f0eec3b-4f9e-4958-87e4-5d3cc72f3059:1` matches the observed suite counts
(383 / 790 / 437 / 11 / 90 / 193+9xf+3xp / 25 legs / 7 skipped). No blocker or
major. The eight remaining findings are advisory minor/nit follow-ups with no
behavioral impact. Remaining risk: deploy-gated live checks (dev smoke,
concurrent re-delivery, `hub_outbox` quarantine alarm, latency, the 7
dev-suite legs) await the human-approved operator gate; archive-time wording
reconciliation (RC-A1..A4, A6, A7) remains with the listed owners.

Handoff: `stage: review-code`, `next: factory`.