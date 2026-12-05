# Code Review — add-event-hub

**Stage:** review-code · **Agent:** code-reviewer
**Reviewed:** branch `change/add-identity-access` @ `5e350eb` (whole change: `services/event-hub/`, the additive `packages/py-common` changes, `infra/lib/event-hub-stack.ts` + wiring + lambda CRs, `contracts/openapi|asyncapi/event-hub.yaml`, `scripts/demo-event-hub.py`, `scripts/smoke-test.mjs`)
**Oracle:** `openspec/changes/add-event-hub/specs/event-hub/spec.md` (9 requirements / 21 scenarios), `design.md` (D1–D10), AGENTS.md §8, the delivered `identity-access` house pattern.

## Verdict: CHANGES_REQUESTED

Two majors (both in `services/event-hub`, owner backend-developer). The capability is
otherwise faithfully implemented: every spec scenario has a real code path, the contracts
and code agree, D10 fails closed, the DSQL rules are respected, and the house style
(tmf_handler seams, deps.py fakes, TMF630 helpers, error model) matches identity-access.
The two majors are failure-path/interaction defects the moto-based suites cannot see —
exactly the m-0015 lesson class — and both would surface at deploy smoke (task 9.2) if
not fixed first.

## Summary

- **Correctness vs specs:** all 21 scenarios are implemented as designed (registration +
  idempotency + 409, envelope rules 0–6 with named-field rejections, per-consumer
  isolated queues with maxReceiveCount 5, sweeper recovery + quarantine, consumer dedupe,
  redrive with audit + 404/403/503 paths, correlation/orderid end to end, fail-closed
  authn/authz). Two failure-path gaps below.
- **Contracts:** OpenAPI/AsyncAPI match the implementation (202 publish, 201+Location
  register, 204 unregister, paging headers, Idempotency-Key required on register/redrive,
  optional + natural key on publish). The envelope drift test pins OpenAPI↔AsyncAPI.
  `build_envelope`/`OutboxWriter`/envelope contract are UNCHANGED (verified by diff);
  the only py-common behavior change is the additive `skip_bare_token_for` (m-0030 fix,
  board-resolved) and `HubPublisher`.
- **AGENTS.md §8:** parameterized values everywhere; identifier interpolation is
  regex-validated (D9/T-7) and constant-only; typed, no `print`, thin handlers, Pydantic
  at the boundary; TMF630 conventions followed; no secrets in step results/logs; no
  durable functions (correctly N/A); no banned services; us-east-2, scale-to-zero,
  cdk-nag acknowledgments all carry written reasons.

## Findings

### rc-1 — major — dead-letter view's 30 s visibility timeout breaks list → inspect → redrive

- **File:** `services/event-hub/src/event_hub/deps.py` / `dead_letters.py:132-147` (`_receive_pages`, `visibility_timeout=30`)
- **Problem:** the live DLQ view receives **without deleting** but with
  `visibility_timeout=30`. A received message is then **invisible to every subsequent
  receive for 30 s**. So after `GET /deadLetter` (or `GET /deadLetter/{id}`) touches a
  message, an immediately following inspect or `POST /deadLetter/{id}/redrive` cannot
  receive it → `_search_for_message` returns None → **404 for a message that exists**.
  The demo script (`scripts/demo-event-hub.py` steps 5→7, poll interval 15 s, inspect and
  redrive seconds after the discovering list poll) and the real-AWS integration check 5
  (`tests/integration/test_event_hub_dev.py:685-722`, list→inspect→redrive back-to-back)
  both perform exactly this sequence and **will fail at deploy smoke**. The unit fakes
  (`conftest.py` `_FakeSqs.receive_message`) do not simulate visibility hiding, which is
  why 126 green tests miss it.
- **Why it matters:** breaks the spec's redrive scenarios in the natural operator flow
  (list → inspect → redrive is the cockpit story) and the Act 4 demo; a 404 "unknown
  message" for a present message is also a wrong error-model outcome.
- **Suggested fix:** use `visibility_timeout=0` for the **view** receives (list/inspect —
  the message must stay immediately re-visible; the view is repeatable), and keep a short
  visibility (e.g. 30 s) **only for the redrive search receive** (it guards against
  concurrent double-redrive and the message is deleted right after). Add a fake that
  models visibility (or a unit test asserting the two call sites use different timeouts)
  so the regression is caught without AWS.
- **Owner:** backend-developer

### rc-2 — major — registration persist failure strands an active row whose rule can never be stopped

- **File:** `services/event-hub/src/event_hub/subscriptions.py:191-213`
- **Problem:** the compensation `try/except` wraps only `provision_subscription`. If the
  **`persist` transaction fails** (or the Lambda dies between provision success and
  persist), the row stays `active` with `queue_name`/`rule_name`/`queue_hub_owned` NULL:
  1. a client retry with the same `Idempotency-Key` re-runs `register_listener`, hits the
     one-active check and gets **409 AlreadyRegistered** — the registration can never be
     completed with that key;
  2. `unregister_listener` then skips `DisableRule` (`rule_name` NULL) and skips queue
     deletion (`queue_hub_owned` NULL) → the provisioned bus rule **keeps delivering to
     the consumer's queue forever**, violating the spec scenario "Unregistered listener
     stops receiving", and the rule/queue leak (no retirement path ever touches them).
  The design's convergence claim ("`RuleAlreadyExists` → describe-and-verify → treat as
  success") also does not hold on retry, because the rule name embeds a **freshly
  generated subscription id per attempt** (`provisioning.py:353`), so a retry never hits
  `RuleAlreadyExists` and would create a **second** rule if it ever got that far.
- **Why it matters:** a narrow but real failure window (DSQL hiccup on one small
  transaction) leaves permanent duplicate delivery and an unkillable rule; the design
  explicitly promises convergence here and the implementation does not deliver it.
- **Suggested fix (either, both preferred):**
  (a) widen the compensation to cover `persist` — on persist failure, best-effort
  `DisableRule` + queue cleanup using the in-memory provisioning record, then retire the
  row and re-raise; and/or
  (b) make the rule name deterministic per consumer (`galaxy-eventhub-rule-<consumerId>`,
  one active registration per consumer makes it unique) so retry genuinely converges via
  the existing describe-and-verify path, and persist the provision record **before** the
  response can be lost (or reconcile NULL `rule_name` on unregister by re-deriving it).
  Add a unit test for the persist-failure path.
- **Owner:** backend-developer

### rc-3 — minor — one-active-per-consumer check-then-insert is not OCC-race-safe (design assumption)

- **File:** `services/event-hub/src/event_hub/subscriptions.py:161-186`; assumption in `design.md` › Data model
- **Problem:** the design claims "OCC retry makes the check-then-insert race-safe (the
  loser retries and sees the winner's row → 409)". DSQL OCC conflicts arise when
  concurrent transactions **write the same record**; two concurrent registrations for the
  same consumer each SELECT (no rows) and INSERT **different** uuid PKs → no conflict →
  both commit → two active rows → two rules delivering to the same queue, and the
  contract's 409 guarantee is violated under concurrency. The implementation faithfully
  implements the design, so this is a design-assumption defect.
- **Why it matters:** low likelihood in the showcase, but the invariant (and the 409
  contract) silently does not hold under concurrent same-consumer registration.
- **Suggested fix:** design-owner decision — accept + document the window, or add a
  DB-level guard (unique index on a maintained "active consumer" column that is NULL when
  retired), or serialize registrations per consumer. **Raised as board challenge m-0039**
  for technical-designer/factory arbitration; no code change requested from this review.
- **Owner:** technical-designer (arbitration), backend-developer (if a guard is decided)

### rc-4 — minor — sweeper bookkeeping failure aborts the whole sweep

- **File:** `services/event-hub/src/event_hub/sweeper.py:177-203`
- **Problem:** publish failures are contained per row (good), but the `event_sweep_state`
  bookkeeping transaction (`record`) and the success `mark` transaction are not: a DSQL
  error there propagates out of `_sweep_table` and aborts the remaining rows **and all
  remaining tables** for that run. The design's containment intent ("one bad row never
  stops the sweep") is only half-implemented.
- **Why it matters:** a transient DSQL error on one row's bookkeeping skips every other
  table's sweep for that minute; the next run recovers, so impact is bounded, but the
  containment is inconsistent.
- **Suggested fix:** wrap the per-row bookkeeping transactions in try/except (log +
  metric, continue to the next row), matching the publish-failure containment.
- **Owner:** backend-developer

### rc-5 — nit — unused IAM grants and protocol surface

- **File:** `infra/lib/event-hub-stack.ts:327-358`; `services/event-hub/src/event_hub/deps.py:69-75`
- **Problem:** the hub API role grants `sqs:ChangeMessageVisibility`,
  `events:DeleteRule/TagResource/UntagResource` that no code path calls, and the
  `EventBusClient` protocol declares `delete_rule`/`tag_resource`/`list_tags_for_resource`
  that nothing uses.
- **Why it matters:** least-privilege and dead-surface hygiene (§8.6, review checklist).
- **Suggested fix:** drop the unused grants and protocol methods (or leave a comment if
  reserved for a named follow-up task).
- **Owner:** devops-engineer (IAM), backend-developer (protocol)

### rc-6 — nit — f-string SQL assembly (constants only)

- **File:** `services/event-hub/src/event_hub/subscriptions.py:90-100`
- **Problem:** `_SELECT_BY_ID`/`_SELECT_SUBSCRIPTIONS_PAGE*` build SQL with f-strings
  interpolating the module-level `_SELECT_COLUMNS` constant. Safe (compile-time constant,
  all values parameterized), but §8.4's letter says "never build SQL with f-strings" and
  identity-access does not do this.
- **Suggested fix:** plain string concatenation of constants or literal SQL strings, to
  match the house pattern.
- **Owner:** backend-developer

### rc-7 — nit — `tmf_helpers` duplicated across services

- **File:** `services/event-hub/src/event_hub/tmf_helpers.py` (vs `services/identity-access/src/identity_access/tmf_helpers.py`)
- **Problem:** the TMF630 helper layer (resource/paging/fields/path-id) is now copied in
  two services. The design acknowledges the scoping, but drift between copies is likely
  as more components land.
- **Suggested fix:** promote to `py-common` in a later change (not this one).
- **Owner:** backend-developer (later change)

## What was done well

- **D10 caller↔component binding** is implemented exactly as designed: claimed component
  extracted pre-validation, absent/malformed source fails closed with 403 without a
  policy call, `sourceComponent` in the Cedar context, and the blanket client grant is
  deliberately absent — with a real-AWS check (task 7.3 #8) proving it against live Cedar.
- **Envelope validation** is thorough: every rule names its field, size bounds and the
  boundary secrets guard are in place, the rejection message never echoes the offending
  value, and the m-0030 false-positive fix is narrowly scoped (bare-token pattern only,
  controlled identifiers only, default behavior unchanged for other callers).
- **Sweeper quarantine** (TM-06) closes the LIMIT-100 starvation correctly and the
  conditional `published_at IS NULL` update is OCC-safe by construction.
- **House style** is consistent with identity-access: deps.py seams, tmf_handler with
  required-by-default auth, TMF630 helpers, TMF error model, correlation handling,
  cdk-nag acknowledgments with written reasons, and the m-0015 lesson applied (all five
  idempotency verbs granted; real-AWS checks written).
- **Tests assert behavior** (named-field rejections, ordering of DisableRule-before-retire,
  compensation, quarantine exclusion, dedupe claim/release), not implementation, and the
  21-scenario traceability matrix is honest about what is unit-verified vs pending deploy.

## Issues for the handoff

| id | severity | owner | detail |
|---|---|---|---|
| rc-1 | major | backend-developer | DLQ view receive hides messages 30 s → list→inspect→redrive 404s on real AWS (demo + integration check 5 fail at deploy smoke) |
| rc-2 | major | backend-developer | persist-failure window strands an active row with NULL rule_name → rule can never be disabled, retry 409s, rule name not retry-stable |
| rc-3 | minor | technical-designer | one-active-per-consumer race (design assumption wrong; board m-0039) |
| rc-4 | minor | backend-developer | sweeper bookkeeping transaction failure aborts the whole sweep |
| rc-5 | nit | devops-engineer | unused IAM grants / protocol methods |
| rc-6 | nit | backend-developer | f-string SQL from constants (§8.4 letter) |
| rc-7 | nit | backend-developer | tmf_helpers duplication (later change) |