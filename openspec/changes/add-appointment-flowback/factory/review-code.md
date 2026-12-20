# Code review: add-appointment-flowback

Verdict: **PASS** (two minor/nit findings, none blocking — listed for follow-up)
Reviewer: code-reviewer · 2026-12-19 · review at git 038c6102 (main)
Build under review: 32b0eb02 (groups 1–7, backend-developer) + 65d3aa70
(group 8 infra, devops-engineer) + b61261cb (group 9 test hardening,
test-engineer). No service-code change between the build and HEAD for the
three changed packages (verified by the test report's `git diff --stat`).

Inputs: proposal.md, specs/{integration-hub,project-management}/spec.md
(3 requirements + 4 requirements; 8 + 11 scenarios), design.md (HLD + LLD,
decisions D1–D12), tasks.md, factory/test-report.md (PASS),
factory/threat-model.md (PASS; tm-1 carried, tm-2/3/4 folded); the build +
infra + test commits above. Board: m-1869/m-1902 (bounded readings,
confirmed), m-1870/m-1952 (build + infra review-requests), m-2011 (test-stage
review-request — answered in-thread m-2205).

---

## Summary

The change delivers the appointment flowback leg exactly as designed: the hub
gains its first inbound event surface and first event production
(`POST /notifications/{systemId}` → one TMF646-named event per accepted
notification), and project-management ingests those events into the single
appointment view with a forward-only lifecycle, exactly-once announcements and
a native-mutation guard. The implementation reuses the delivered machinery
throughout — the callback receiver's auth helpers (extracted to one shared
`verify_inbound`, two routes), the compile-validated data-only JSONata path,
the `OutboxWriter`/`build_envelope` outbox pattern, the delivered consumer
claim pattern and the delivered appointment event writers — so there is no
second auth implementation, no envelope drift and no duplicated py-common
functionality. The 15 migrations follow every DSQL rule (CREATE INDEX ASYNC,
no CREATE TYPE, text+CHECK enums, parameterized SQL, one DDL statement per
file, drop/recreate/async-validate for the two CHECK widenings) and the
numbering discipline holds (hub 0016–0023 contiguous; PM 0115–0121 inside the
allocated 0115–0139 range with no collision against the parallel cluster's
0090/0091). The infra is additive and least-privilege (dedicated publisher
client + source-scoped Cedar permit, five-verb dedupe grant, EventBridge-only
queue policy, no new stack, no Cedar on the consumer per D11).

**Gates re-run during this review (all green):**
- `services/integration-hub`: `test_notifications.py` + `test_m2m.py` +
  `test_migrations.py` — 47 passed; `ruff check` + `mypy --strict` (20 files)
  clean.
- `services/project-management`: `test_flowback.py` +
  `test_flowback_consumer.py` + `test_appointment_flowback_guard.py` +
  `test_appointments.py` — 109 passed; `ruff` + `mypy --strict` (23 files)
  clean.
- `packages/py-common`: `test_envelope_extensions.py` — 4 passed; `ruff` +
  `mypy --strict` (16 files) clean.
- `tests/contract/test_appointment_flowback_contract.py` — 11 passed.
- `infra`: jest `integration-hub-stack` + `project-management-stack` — 77
  passed.

---

## Focus-area verification

### 1. Hub notification ingress

- **Shared `verify_inbound` (one implementation, two routes):** verified —
  `receiver.verify_inbound` dispatches on `entry.callback.verification`
  (`hmac-sha256` / `oauth-bearer`, else fail-closed 401); `receive_callback`
  and `notifications.receive_notification` both call it. The delivered
  `_verify_hmac` lost its `system_id` parameter (it was unused in the canonical
  string); the HMAC canonical string `"<X-Galaxy-Timestamp>.<raw body>"`,
  constant-time compare and the 5-minute absolute replay window are unchanged.
  `test_shared_helper_verifies_identically_for_both_routes` pins valid /
  tampered / stale / future / unsigned against the same fixture secret for both
  routes.
- **Closed `NotificationMapped` model with per-eventKind rules:** verified —
  `extra="forbid"`; `create` requires `validForStart < validForEnd`; `update`
  requires ≥1 of state / window / place / participants; `state` is the TMF646
  enum. Tests cover every rule, the unknown-eventKind and bad-state rejections,
  and the 256 KB bound checked **before** evaluation
  (`test_size_bound_is_checked_before_evaluation`).
- **Accept transaction (dedupe + audit + outbox, event_id pre-linked):**
  verified — `_ingest` writes the `hub_outbox` row first (its id **is** the
  envelope `eventId`), then the `hub_notification` accepted row with
  `event_id = outbox_row.id`; one OCC-retried DSQL transaction; `assert_no_secrets`
  guards the full envelope (the raw vendor body never enters it). On the dedupe
  triple's 23505 the transaction rolls back and the dedupe-hit branch runs
  (point-read the winner → best-effort single republish of an unpublished row →
  unconditional `200 duplicate`). The dedupe-hit republish reads the envelope
  from the outbox `payload` column (confirmed: `OutboxWriter.write` stores the
  full envelope there), so the republished envelope is byte-identical.
- **Router arm covering the full response table:** verified —
  `notification_handler` (`tmf_handler`, `exempt=True` like the callback
  receiver — handler-side per-entry auth, never user tokens) dispatches
  `POST /notifications/{systemId}`; the suite drives `router.handler` through
  every branch: 404 ×2 (unknown + no-declaration), 401, 400 PayloadTooLarge,
  400 InvalidNotificationPayload (+ audit row + `payload_hash` + zero
  envelopes), 200 accepted, 200 duplicate, 503 (publish failure, rows
  committed). The 500 leg rides the delivered `map_exception`.
- **First-time hub event production:** verified — `_event_spec` sets
  `component=integration-hub`, `subject=externalRef`, `order_id=None` (no
  `orderid`); the envelope carries `source = urn:galaxy:integration-hub`
  (boundary-enforced form, D3), extensions `systemid` / `externalid` /
  `correlationid` (merged under the platform keys by `build_envelope`). The
  asyncapi contract consts + required extensions + no-orderid are pinned by the
  contract suite in both directions (contract→code examples and code→contract
  envelopes). The `m2m.py` publisher identity reads the secret from Secrets
  Manager at run time, caches the token 55 min, and never logs or echoes the
  secret (one fixed log line; the failure path names only the exception type).

### 2. PM flowback

- **Pure transition policy (every row):** verified — `flowback.apply_notification`
  is a pure module (no I/O, no clock); the states × notification table matches
  design › Handlers › 3 row for row, including the D7 create rule (initial
  state `initialized` default, `confirmed` accepted, any other rejected
  `initial-state-not-allowed`), the D7 confirmed-reschedule bound, terminal
  no-resurrection, the no-op (idempotent re-application, not a rejection) and
  the closed reason set. `test_flowback.py` covers every row and every reason
  code. The two bounded readings (m-1869, confirmed m-1902) are implemented and
  pinned: the `initialized` row's wider machine and the registry inbound
  save-time check.
- **D8 409 native-mutation guard + tm-3 mass-assignment proof:** verified —
  the guard sits after `_authorize_manage` and before any transaction, reads
  the probe-loaded row's `source` (immutable for the row's lifetime, so the
  probe-time check is sound), raises `409 StateConflict` naming system +
  external reference, commits nothing and publishes no event. The tm-3 proof is
  genuine: `source`/`sourceSystemId`/`sourceExternalRef` are outside
  `APPOINTMENT_PATCHABLE`, and `domain.validate_patch_keys` rejects them with a
  400 naming the key — the parameterized test asserts the row is unchanged and
  zero events. The delivered appointment suite stays green unmodified (native
  path bit-for-bit).
- **Additive readOnly source fields:** verified — `appointment_to_resource`
  serializes `source` (default `native`), `sourceSystemId`, `sourceExternalRef`
  (null omitted by the platform convention); list/get serve both sources through
  the delivered query with the same scoping and `X-Total-Count`/`X-Result-Count`
  headers; `fields=` selection works unchanged; zero new Cedar policy (D11 —
  the unassigned-PM 403 fixture passes with no new policy).
- **Idempotent flowback_consumer with exactly-once announcements:** verified —
  the consumer claims on `eventId` **before** any side effect (conditional
  PutItem, TTL 7 days, claim released on transient failure), branches on
  `detail.type` (the two hub types drive ingestion; other
  `galaxy.integration-hub.*` → dedupe + log, no behavior), runs one OCC-retried
  ingestion transaction (resolve projectRef → siteRef verified to belong →
  match-first by `(source_system_id, source_external_ref)` → policy), and writes
  the announcement into `project_outbox` **inside the same transaction** via the
  delivered writers. The inbound event's `correlationid` is carried into the
  announcement (D9 — processing runs under `use_correlation(inbound)`; pinned by
  `test_completion_applies_publishes_one_state_change_event_with_carried_correlation`,
  which asserts both the envelope `correlationid` and `data.correlationId`).
  Applied reschedules and rejected flowbacks publish nothing (parameterized over
  the closed reason set). The three dedupe layers (claim + in-transaction match
  + unique-index backstop) and the rejection audit's unique `event_id` key are
  all present.

### 3. The 15 migrations

Verified against the DSQL rules and the design's data model:
- **Hub 0016–0023:** `inbound` jsonb column (never filtered — jsonb correct);
  `hub_notification` audit+dedupe with closed outcome/event_type CHECKs and
  `payload_hash`; `CREATE UNIQUE INDEX ASYNC` on the dedupe triple (NULL-bearing
  rejected rows distinct); `hub_outbox` statement-for-statement from
  `OUTBOX_DDL` (parity-tested) + `CREATE INDEX ASYNC`; the `direction` CHECK
  widening via the delivered 0013–0015 drop/recreate/async-validate precedent,
  one DDL statement per file.
- **PM 0115–0121:** additive `source`/`source_system_id`/`source_external_ref`
  (typed columns for the match key; DEFAULT `native` backfills); `source` CHECK
  NOT VALID + async validate; `CREATE UNIQUE INDEX ASYNC` backstop (native rows
  `(NULL, NULL)` distinct — constrains external rows only);
  `project_flowback_rejection` + unique `event_id` index + `created_at` index.
- **Numbering discipline:** hub 0016–0023 contiguous after 0015; PM 0115–0121
  inside the allocated 0115–0139 range, no collision with the parallel
  cluster's 0090/0091 (below the range). The infra migration bundles are
  byte-identical copies (spot-verified 0017 + 0119). No `CREATE TYPE`, no
  `TRUNCATE`, no temp tables, no destructive change to a delivered table.

### 4. AGENTS.md §8 standards

- **Contracts/TMF:** the additive surfaces match the applied contracts
  (integration-hub v1.2.0, asyncapi/integration-hub, project-management v1.4.0);
  TMF630 conventions hold (TMF `Error` on every failure, `NotificationResponse`
  enum, readOnly source fields, `fields=` unchanged); generated models not
  hand-edited.
- **Sync/async/idempotency:** the hub route uses the dedupe triple as the
  natural key (no Powertools idempotency table — the unique key is the stronger
  transactional mechanism, per design); the consumer uses the eventId claim +
  match + unique backstop. Retry ownership is layered (the route performs no
  internal retries beyond OCC; the consumer's retries are owned by SQS + DLQ).
- **DSQL:** parameterized SQL only (every new statement); OCC retry via
  `db.transaction`; typed columns for every filtered/matched field; small
  transactions; outbox in the same transaction.
- **Secrets:** the publisher secret is read from Secrets Manager at run time,
  never in code/logs/events/step results; `assert_no_secrets` guards every
  outbox and audit row; the raw vendor body is never stored (SHA-256
  `payload_hash` only).
- **Correlation:** `X-Correlation-Id` propagated; the inbound correlation id
  carried into the announcements; structured logs with `correlation_id`.
- **No `print`;** typed everywhere (`mypy --strict` clean); thin handlers (the
  router arm delegates to `notifications.receive_notification`; the consumer
  delegates to `_ingest`).

---

## Findings

| id | Severity | Finding | file:line | Owner | Board |
|---|---|---|---|---|---|
| RC-1 | nit | The hub `NotificationMapped` types `relatedParty`/`relatedPlace` as open dicts while the PM consumer's closed model is strict (`_Participant` requires non-empty `id`+`role`); a mapping yielding a participant without an id is accepted by the hub (200, published) then rejected downstream as `payload-invalid` — an accept-vs-reject divergence the design calls "should never occur". Suggest tightening the hub model to the same closed shape (catch at ingress) or documenting the divergence. | `services/integration-hub/src/integration_hub/notifications.py:134-135`; `services/project-management/src/project_management/flowback_consumer.py:136-144` | backend-developer | m-2207 |
| RC-2 | nit | A bare (unprefixed) `inbound.notification.mapping` ref leaves a forward-looking ownership gap: `hub_mapping.id` is globally unique and `_check_mapping_ref` accepts a bare id, so system A can declare `m1` before it exists and, if system B later creates `m1`, A's next delivery resolves B's mapping (the save-time ownership/direction check applies only when the mapping exists; `resolve_active_mapping` checks neither). Contained (trusted-internal-author TB-5; worst case a 400 + audit or an event shaped by B's mapping). Suggest requiring the prefixed `<systemId>/<mappingId>` form for inbound declarations (the contract's own example already uses it). | `services/integration-hub/src/integration_hub/registry.py` (`_check_inbound_mapping`, `_check_mapping_ref`); `services/integration-hub/src/integration_hub/mappings.py:465-478` | backend-developer | m-2204 |

Both are minor/nit — **neither blocks the verdict**. They are filed as board
challenges (raiser-closes) for backend-developer to adjudicate or fix in a
follow-up.

### Verified-acceptable observations (not findings)

- **Concurrent-create convergence (PM):** `db.transaction` retries only
  `40001`/`OC000`, not `23505`; a concurrent same-pair create that loses on the
  unique index converges via SQS redelivery (claim released → reprocess →
  match-first → update branch) rather than an in-transaction retry. The design
  text ("the losing transaction retries") describes the `40001` path; the
  `23505` path is effect-free via redelivery. No double-create is possible once
  the index exists. Accepted.
- **Dedupe-hit republish under concurrent re-delivery** can duplicate the
  envelope on the bus (the documented at-least-once guarantee with consumer
  `eventId` dedupe as the final layer) — pinned in the test report's risky-spot
  notes; the concurrency leg is a deploy-smoke observation. Accepted.
- **Consumer claim ordering** (claim-before-process, release-on-transient)
  differs from the delivered projection consumer's claim-after-commit (RC-2);
  both are effect-free under their own invariants. Accepted (design Entry 2
  step 2).
- **The 24 pre-existing `test_project_management_contract.py` failures** on main
  are out of this change's scope (parallel-cluster contract paths the delivered
  router does not implement yet; red-flag m-2010, owner factory). The
  appointment-flowback legs are 25/25 green and 32b0eb02 touched none of the
  affected files.

---

## What was done well

- **Reuse over duplication:** the shared `verify_inbound` (one auth
  implementation, two routes), the delivered JSONata/outbox/consumer/writer
  machinery, and the verbatim-shaped `m2m.py` — no second auth path, no envelope
  drift, no duplicated py-common functionality.
- **The pure policy module** (`flowback.py`) is genuinely pure and the test
  suite covers every row of the transition table and every closed reason code —
  the strongest part of the change.
- **The tm-3 mass-assignment proof is sensitive:** it asserts the row is
  unchanged and zero events, against the delivered closed patch model, not a
  vacuous check.
- **The dedupe-hit convergence pin** (republish-once + `200 duplicate` + one
  row) and the three-layer PM idempotency are exactly the design's convergence
  story, tested.
- **Infra least-privilege:** the source-scoped Cedar permit, the five-verb
  dedupe grant, the EventBridge-only + SSL-only queue policy, the per-callback
  registration idempotency key (the fixed-key replay trap caught and fixed), and
  the no-new-stack / no-new-Cedar-on-consumer discipline.
- **Migration discipline:** parity-tested `hub_outbox`, the drop/recreate/
  async-validate CHECK widenings, and the allocated-range numbering with the
  parallel-cluster collision check.

---

## Verdict

**PASS.** Every spec requirement and design decision is implemented as designed;
the contracts, DSQL rules and AGENTS.md §8 standards hold; the tests assert
behavior and cover the error paths; the two findings are minor/nit follow-ups
(RC-1, RC-2), filed on the board for backend-developer. No blocker or major.

Handoff: `stage: review-code`, `next: factory`.
---

# Docs-review addendum (tasks 10.1-10.3, commit 59e77e99)

Verdict: **PASS** — reviewed 2026-12-19 · board thread m-2218 (tech-writer
review-request). Verification pass on the docs diff against the delivered
code; the build-stage verdict above stands.

Checked the five risky spots the review-request named:

1. **Accuracy against delivered code** — the ingress pipeline exists as
   documented (router.py dispatch arm at the `notifications` segment →
   `notifications.receive_notification`; `receiver.verify_inbound` is the
   shared helper used by both inbound routes); the flowback consumer
   (`flowback_consumer.py` + pure `flowback.py` policy) and the D8 409 guard
   in `appointments.py` are present; the DLQ redrive path
   (`dead_letters.py` list/retrieve/redrive) and the sweeper quarantine
   (`event_sweep_state` + the `NOT EXISTS` eligibility exclusion) match the
   runbook.
2. **Operation count 19→21** — the 1.2.0 contract carries exactly 21
   `operationId`s (verified by count); correcting the historical off-by-one
   is right — the contract is the source of truth.
3. **Demo registry shape** — the contract requires `operations` `minItems: 1`;
   the demo's single minimal operation is valid. The dev-suite fixture's
   `"operations": []` is the known red-flag m-2216 (test-engineer) — the demo
   does not depend on it.
4. **Quarantine redrive operator path** — confirmed intended: the sweeper's
   success path deletes the `event_sweep_state` row, so the operator DELETE
   (DSQL admin) + next-sweep republish is the only path, and the runbook
   documents exactly that.
5. **Pending markers** — the demo/runbook are written against the dev-suite
   oracle with deploy task 11.1 pending; nothing is claimed delivered-and-
   deployed that is not.

Data-model claims spot-checked: hub migrations (incl. `hub_notification`
0018) and PM migrations 0115-0121 exist as documented.

Handoff: `stage: review-code`, `next: factory`.
