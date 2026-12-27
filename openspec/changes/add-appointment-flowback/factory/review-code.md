# Code review: add-appointment-flowback

Verdict: **PASS** (no blocker or major finding; RC-1 and RC-2 verified fixed and
closed; eight advisory minor/nit items listed for follow-up)
Reviewer: code-reviewer · 2026-12-27 · full review of the change on branch
`change/add-appointment-flowback` (committed state through `a56c4409`: build
`32b0eb02`, infra `65d3aa70`, tests `b61261cb`, docs `59e77e99`, DSQL migration
fix `7c8cf348`; plus the working-tree round: tm-1 requirement by
product-analyst `70167845`, RC-1/RC-2 fix by backend-developer `90f3337a`,
LLD/contract reconciliation by technical-designer `410fd53f`, tasks rewrite by
delivery-planner `bcb5d155`, docs refresh by tech-writer `3c692224`, re-test by
test-engineer `4bd6bbd7`)

Implementation digest: `4cb15f092da6834e91edc596a28938271fd02e673bda233d7b7de36e0f7f2d1b`
(`evidence digest add-appointment-flowback` run immediately before this review
and again after this report was written — identical; no implementation change
during verification)
Test receipt: `4bd6bbd7-0eae-4fc0-ad77-063bd2bb0108:1` (factory/test-report.md
PASS; validation receipt `6167c3f4-fa15-4493-b743-5437509c601e:1`)

Inputs: proposal.md, specs/integration-hub/spec.md (3 requirements / 8
scenarios), specs/project-management/spec.md (5 requirements / 14 scenarios,
including the landed "Native mutations of externally sourced appointments are
refused" + 3 scenarios), design.md (HLD + LLD, D1–D12, recorded review
dispositions), contracts/openapi/{integration-hub,project-management}.yaml,
contracts/asyncapi/integration-hub.yaml, tasks.md (factory 0.1.0 grammar,
operator gate), factory/test-report.md, factory/threat-model.md, and the
code/tests. Board: m-2934 (backend-developer review-request — ack + answer),
m-3124 (test-engineer review-request — ack + answer), m-2207 and m-2204
(verified + closed as raiser).

---

## Summary

The change delivers the appointment flowback leg as designed: the integration
hub gains its first inbound notification surface (`POST /notifications/{systemId}`
→ one TMF646-named event per accepted notification) and its first event
production, and project-management ingests those events into the single
appointment view with a forward-only lifecycle, exactly-once announcements and
a native-mutation refusal. The implementation reuses the delivered machinery
throughout (shared `verify_inbound` auth, compile-validated data-only JSONata
mappings, `OutboxWriter`, the delivered consumer claim pattern, the delivered
appointment event writers) with no second auth path, no envelope drift and no
duplicated py-common functionality.

**Production-code delta since the previous PASS (build `32b0eb02` + infra +
tests + docs) is limited to `services/integration-hub/src/integration_hub/notifications.py`
and `services/integration-hub/src/integration_hub/registry.py`** (confirmed by
`git diff --stat` against base `a56c4409`: the other changed files are the new
spec requirement, contracts, design, tasks, docs, test-report and tests).
Everything else in the change is unchanged from the previously verified build
and was re-confirmed by the fresh suites below.

**Changes since the prior PASS, verified against the real diff:**

1. **RC-1 / m-2207 (hub ingress participant/place shape) — fixed, verified,
   closed.** `notifications.Participant` and `notifications.Place` now mirror
   the PM consumer's `_Participant` / `_Place` exactly (`id` + `role` required
   non-empty, `name` optional; place `id`/`name` optional; `extra="forbid"`);
   `NotificationMapped.relatedParty` is `list[Participant] | None` and
   `relatedPlace` is `Place | None`; `_mapped_to_event` dumps them with
   `exclude_none=True` so absent optional keys stay absent in the published
   envelope. A malformed mapping now answers `400 InvalidNotificationPayload`
   with a `rejected_mapping` audit row and zero envelopes (pinned by the 4
   parametrized ingress tests + the positive closed-shape publish test). The
   contract (asyncapi `additionalProperties: false` on the participant items
   and `relatedPlace`, `minLength: 1` on `id`/`role`) and design are reconciled.
2. **RC-2 / m-2204 (bare inbound mapping refs) — fixed, verified, closed.**
   `_check_mapping_ref` gained `require_prefix`, and `validate_entry_payload`
   passes `require_prefix=True` for `inbound.notification.mapping`, so a bare
   id is rejected `400 InvalidInput` naming the required `<systemId>/<mappingId>`
   form on both create and PATCH; operation `requestMapping`/`responseMapping`
   keep the delivered bare-id rule; a not-yet-existing **prefixed** ref is still
   accepted as forward-looking; `_check_inbound_mapping` keeps the
   exists-then-ownership/direction check. Six new registry tests pin all of
   these.
3. **tm-1 landed:** the ADDED requirement "Native mutations of externally
   sourced appointments are refused" and its 3 scenarios are in
   `specs/project-management/spec.md`; `git diff` shows the requirement text
   matches the implemented D8 guard (409 `code` `409`, `reason` `StateConflict`,
   message naming system id + external reference, record unchanged, no event,
   native rules unchanged). The three new tests in
   `test_appointment_flowback_guard.py` assert observable behavior only (409
   body, unchanged DB window/state/cancelled_at/source, zero publisher events
   and zero outbox rows; native control 200 with the new window, state
   `initialized`, zero events).
4. **Contracts/design reconciled:** integration-hub OpenAPI prefixed inbound
   ref descriptions and `PayloadTooLarge` prose; asyncapi closed
   participant/place; design Dispositions note + Contracts 1/2, Workflows
   Entry 1 steps 4/6, Handlers 3/4, traceability counts (5 PM / 14 scenarios,
   3 hub / 8 scenarios).
5. **tasks.md rewritten** to factory 0.1.0 grammar: 27 completed tasks with
   `[files:]` + `verify:`, Global constraints, Review focus bullets; deploy
   task 11.1 replaced by a non-task operator gate (`stages.deploy=false`,
   human approval) — consistent with `.factory/config.json`; no executable
   deploy automation remains.
6. **Docs refreshed** (hub/PM READMEs, runbook, demo): prefixed inbound ref,
   closed participant/place ingress, audit comment, demo setup order
   entry → mapping → activate (consistent with the delivered save-time rules
   and the fixed dev fixture).
7. **Test stage refresh:** 22 scenarios (8 hub + 14 PM) traced to named passing
   tests; RC-1/RC-2 rows; 5 review-focus rows; m-2216 (`operations: []` →
   one valid `bookAppointment` operation) and m-3095 (fixture order
   entry → mapping → activate) fixed in `tests/integration/test_appointment_flowback_dev.py`
   (7 legs collect and skip by default).

---

## Gates re-run during this review (all green)

| Check | Command | Result |
|---|---|---|
| integration-hub lint | `uv run ruff check .` + `uv run ruff format --check .` | clean (45 files formatted) |
| integration-hub types | `uv run mypy --strict src` | Success: 0 issues in 20 source files |
| integration-hub tests | `uv run pytest -q` | **383 passed**, 0 failed, 1 warning (pre-existing `galaxy_common.testing` TEST-ONLY notice) |
| project-management lint | `uv run ruff check .` + `uv run ruff format --check .` | clean (79 files formatted) |
| project-management types | `uv run mypy --strict src` | Success: 0 issues in 33 source files |
| project-management tests | `uv run pytest -q` | **790 passed**, 0 failed, 162 warnings (Powertools dimension/idempotency warnings — see RC-A8) |
| py-common lint/types/tests | `uv run ruff check .`; `uv run mypy --strict src`; `uv run pytest -q` | clean; 0 issues in 17 files; **437 passed** |
| flowback contract | `uv run --with schemathesis pytest tests/contract/test_appointment_flowback_contract.py -q` | **11 passed** |
| OpenSpec strict | `npx openspec validate add-appointment-flowback --strict` | valid |
| Evidence digest | `evidence digest add-appointment-flowback` before/after | identical `4cb15f09…2d1b` |
| Migration bundle parity | `diff` service migrations vs infra bundled SQL (hub 0016–0023, PM 0115–0122) | byte-identical |

Reported by the test stage and not re-executed here (no code change since):
hub contract 90 passed; PM contract 193 passed / 9 xfailed / 3 xpassed / 0
failed; redocly and asyncapi lint clean. Not re-run: `infra` jest suites
(unchanged this round) and the deploy-gated dev suite (7 skipped by design).

---

## Whole-change verification (fresh pass)

- **Hub ingress:** `POST /notifications/{systemId}` arm in `router.py`
  delegates to `notifications.receive_notification`; one shared `verify_inbound`
  for both callback and notification routes; 256 KB bound before evaluation;
  active mapping resolved without cache; closed `NotificationMapped` (now with
  the closed Participant/Place); accept transaction writes the `hub_outbox`
  row first and links `hub_notification.event_id` to it; dedupe-hit branch
  republishes an unpublished row once and acks `200 duplicate`; post-commit
  publish failure → `503`; envelope `source = urn:galaxy:integration-hub`,
  `subject = externalRef`, extensions `systemid`/`externalid`/`correlationid`,
  no `orderid`.
- **PM flowback:** pure `flowback.apply_notification` transition policy matches
  the design table (forward-only, confirmed reschedule bound, terminal refusal,
  no-op, closed reason set); consumer claims on `eventId` before side effects,
  resolves project/site in-transaction, matches on
  `(source_system_id, source_external_ref)`, writes the announcement in the
  same transaction via the delivered writers with the inbound correlation id
  carried; rejected flowbacks and applied reschedules publish nothing.
- **D8 guard:** `appointments.patch_appointment` refuses `source == "external"`
  after `_authorize_manage` and before any transaction, with the 409 message
  naming system + reference; migrates nothing, publishes nothing; native path
  unchanged. The readOnly source fields cannot be set via merge-patch (closed
  patch model rejects them; tested).
- **Migrations:** hub 0016–0023 and PM 0115–0122 follow the DSQL rules —
  parameterized DDL, `CREATE INDEX ASYNC`, no `CREATE TYPE`, `text` + CHECK,
  drop/recreate/async-validate CHECK widening, DSQL-compatible nullable
  `ADD COLUMN` (0115) plus the idempotent DML backfill (0122) and explicit
  `'native'` on native inserts (`repository.py:1307-1316`); infra bundles
  byte-identical.
- **Infra:** additive publisher identity + Cedar `publishEvent` permit bound to
  `sourceComponent == "integration-hub"`, `GALAXY_OUTBOX_TABLES += hub_outbox`,
  flowback queue + DLQ (`maxReceiveCount` 5) + consumer role least privilege
  (five DynamoDB verbs, no Cedar), second idempotent hub-registration CR; no new
  stack, us-east-2 only.
- **Contracts/TMF/standards:** additive surfaces match the applied contracts;
  TMF `Error` on every failure; `NotificationResponse` enum; readOnly source
  fields; `fields=` untouched; parameterized SQL; secrets only in Secrets
  Manager; structured logs with correlation ids; thin handlers; no `print`;
  `mypy --strict` clean; generated code not hand-edited.

---

## Findings

### Resolved in this round (verified, threads closed)

| id | Severity | Finding | Resolution verified | Owner | Board |
|---|---|---|---|---|---|
| RC-1 | nit (resolved) | Hub ingress accepted malformed participant/place while the PM consumer rejected it downstream (`payload-invalid`) — accept-vs-reject divergence. | `notifications.py:104-126` closed `Participant`/`Place` models + `model_dump(exclude_none=True)` in `_mapped_to_event`; asyncapi/design updated; 4 ingress rejection tests + positive publish-shape test green in the 383. | backend-developer | m-2207 verified + closed |
| RC-2 | nit (resolved) | Bare `inbound.notification.mapping` ref allowed a forward-looking ref to resolve another system's globally-unique mapping id. | `registry.py:336-362` `require_prefix`; `registry.py:626-630` passes `require_prefix=True`; `_check_inbound_mapping` unchanged; create + PATCH tests, forward-looking prefixed, wrong-direction, wrong-owner and operation-ref tests green in the 383. | backend-developer | m-2204 verified + closed |

### Advisory findings (minor/nit — PASS allowed without a code fix)

| id | Severity | Finding | file:line | Owner | Disposition |
|---|---|---|---|---|---|
| RC-A1 | minor | Proposal still states the Project Portal "already lists appointments" and is "the single PM view" (spec-validator adv-1). Verified false: the Portal has no appointment code (roadmap #22 planned); the delivered single view is the project-management appointment list API, which the spec scenarios and implementation use. `design.md:1459` echoes the claim (technical-designer's file). Wording only — no behavior or spec-scenario gap. | `proposal.md:32`, `proposal.md:51`; `design.md:1459` | product-analyst | advisory |
| RC-A2 | minor | Merged-spec precedence is unstated (spec-validator adv-2): the delivered main-spec requirement "Appointment lifecycle follows TMF646" (reschedule only while `initialized`, disallowed transitions 409) has no source qualifier, while the ADDED external-lifecycle requirement applies externally sourced reschedules while `confirmed` and the new refusal requirement refuses native mutation of external records. The implementation correctly branches on `source` (D7/D8, ADR-0031; guard reads `row["source"]`, flowback policy only runs for external records). Add one sentence scoping the delivered rules to natively sourced records in the ADDED requirement before archive; no code change. | `specs/project-management/spec.md:36-38`, `:86-88` | product-analyst | advisory |
| RC-A3 | minor | "External lifecycle changes are announced as events" opens "Each applied external appointment change SHALL publish exactly one event" (spec-validator adv-3), while D9, `test_applied_reschedule_publishes_nothing` and the demo state that an applied external reschedule publishes nothing (delivered semantics: a reschedule is not a state change). The implementation matches D9 and the requirement's own create/state-change enumeration. Tighten the sentence before archive; no code change. | `specs/project-management/spec.md:66` | product-analyst | advisory |
| RC-A4 | minor | "Unresolvable flowback notifications are rejected and audited" requires a "4xx TMF-shaped error" on an event-consumer path with no HTTP responder (spec-validator adv-4). D10 records the reading (TMF-Error-shaped non-empty code/reason stored in `project_flowback_rejection` + logs); the implementation stores `error_code` default `'400'`, non-empty `reason_code`/`reason_message` and the correlation id. Reword for the async path; no code change. | `specs/project-management/spec.md:29-34` | product-analyst | advisory |
| RC-A5 | minor | Design LLD data model is stale after the DSQL-compatibility fix `7c8cf348`: it still shows 0115 as `ADD COLUMN source text NOT NULL DEFAULT 'native'` with "backfill via the DEFAULT — no data migration" and "no data backfill", lists seven PM migrations `0115–0121` (range usage `0115–0121`, line 1088; "seven migration files (0115–0121 above)", line 1580). Delivered: 0115 adds nullable columns, 0122 idempotent DML backfill sets `'native'`, the native INSERT writes `source='native'` explicitly (`repository.py:1307-1316`), and the CHECKs stay NOT VALID + async validate. Behavior is correct; update the LLD to the delivered 8-file set. | `design.md:1007-1023`, `:1088`, `:1092`, `:342`, `:1580` | technical-designer | advisory |
| RC-A6 | minor | Task 3.1 still says "(0115, DEFAULT 'native' backfills)" and its `[files:]` list omits `0122_backfill_project_appointment_source.sql`, so the plan's file inventory is one file short of the delivered migration set. | `tasks.md:47` | delivery-planner | advisory |
| RC-A7 | nit | Docs cite the PM migration set as `0115–0121` and "DEFAULT `native` backfills"; delivered is `0115–0122` with the explicit backfill. | `docs/demo/add-appointment-flowback.md:39`, `docs/runbooks/appointment-flowback.md:28`, `services/project-management/README.md:259`, `:806` | tech-writer | advisory |
| RC-A8 | nit | PM test run emits 162 warnings not mentioned in the test report: `PowertoolsUserWarning: Dimension 'outcome'/'entry' … has already been added` (16 from the new `test_flowback_consumer.py`, the rest from delivered `test_consumer.py`/`test_writes.py`/`test_projection.py`) plus an idempotency `register_lambda_context` UserWarning. Cause: the module-level `Metrics` instance re-adds dimensions per message/invocation (`flowback_consumer.py:706,744,761,776`), matching the delivered consumer pattern; behavior is unaffected (last value wins). Clear dimensions per invocation or record the noise in the test report. | `services/project-management/src/project_management/flowback_consumer.py:706-777` | backend-developer | advisory |

None of the advisory items affects an implemented behavior or a spec
scenario; each is a wording/inventory/observability-noise follow-up. They are
posted on the board as non-actionable messages for their owners.

---

## What was done well

- **Reuse over duplication:** one shared `verify_inbound` (two routes, one auth
  implementation), the delivered JSONata/outbox/consumer/writer machinery, and
  the verbatim-shaped `m2m.py` — no second auth path, no envelope drift.
- **RC-1/RC-2 fixes are exact and test-first:** the closed `Participant`/`Place`
  models mirror the PM consumer field-for-field; the prefixed-ref check is
  scoped to `inbound.notification.mapping` so operation refs stay unchanged;
  both red→green transitions were observed and are pinned by named tests.
- **D8 guard and its new tests:** the refusal sits after the Cedar decision and
  before any transaction, names system + reference, and the new scenario tests
  assert observable state (409 body, unchanged row, zero events) rather than
  implementation details — including the native control case.
- **Pure flowback policy** (`flowback.py`) with a row-for-row transition table
  and closed reason set — the strongest part of the change.
- **Idempotency story:** hub dedupe triple in one transaction with the outbox;
  consumer eventId claim + match backstop + unique index; rejected flowbacks
  and reschedules publish nothing.
- **Migration discipline:** DSQL-compatible nullable ADD COLUMN + idempotent
  backfill, drop/recreate/async-validate CHECK widenings, byte-identical infra
  bundles, allocated-range numbering.
- **Plan and docs hygiene:** tasks.md converted to the factory 0.1.0 grammar
  with explicit files and verify conditions, deploy automation correctly
  replaced by a human-approved operator gate, and the docs/demo re-ordered to
  the delivered API's entry → mapping → activate sequence.

---

## Verdict

**PASS.** Every spec requirement and design decision is implemented as
designed; the contracts, DSQL rules and AGENTS.md §8 standards hold; the tests
assert behavior and cover the error paths; RC-1 and RC-2 are verified fixed and
closed; the eight remaining findings are advisory minor/nit follow-ups with no
behavioral impact. No blocker or major.

Handoff: `stage: review-code`, `next: factory`.
