# Code review: add-notification-service

Verdict: **CHANGES_REQUESTED** (2 major, 2 minor, 4 nits — no blockers)
Reviewer: code-reviewer · Date: 2026-12-16 · Reviewed at git `4cb8fc9e`
(inputs: proposal.md, specs/notifications/spec.md, design.md, tasks.md,
factory/test-report.md (PASS), factory/threat-model.md,
contracts/openapi/notifications.yaml, contracts/openapi/simulators/email-capture.yaml,
contracts/asyncapi/notifications.yaml; implementation: `services/notifications`
(25 src modules, 18 migrations) + `simulators/email-capture` (5 src modules),
commits `430dedf2`, `5e145c21`, `0e4edb50`, `4cb8fc9e`)

## Summary

The change is high quality overall: the TM-2 post-commit dedup ordering is
implemented exactly as the threat model pins it (read-check → process →
post-commit best-effort marker write, DSQL unique key authoritative), owner
scoping is structural (recipient bound from the verified token subject only,
single-statement SQL with the recipient in the WHERE), the rules API is a
faithful TMF630 surface (closed Pydantic models, merge-patch, required
Idempotency-Key, paging headers, `fields=` allow-lists that never reach SQL),
the email transport is plain-text with CR/LF stripping and Secrets-Manager-only
keys, the checkpointed sweep is atomic per task with checkpoints exempt from
retention, and R9 scoping holds by construction (no recipient parameter exists).
All delivered suites were re-run green at HEAD (222 unit + 19 security + 22
simulator + 57 contract). Two major findings block: an N+1 DSQL pattern on the
hot read surface (the design's own inline-mirror note prescribes the fix), and
a crash window that can strand email deliveries at `pending` forever with no
recovery path (spec R7's resend guarantee does not reach that state). Both are
implementation-side fixes owned by backend-developer.

## Verification performed

- Re-ran every delivered suite at HEAD: `services/notifications/tests` 222
  passed; `tests/security/test_notifications_security.py` 19 passed;
  `simulators/email-capture/tests` 22 passed;
  `tests/contract/test_notifications_contract.py` +
  `test_notifications_email_capture_contract.py` 57 passed (Schemathesis
  conformance included — TEST-N1 pins green).
- TEST-N1 fix verified: `rules.rule_to_response` omits `sweepWindowDays` when
  null (rules.py:216-218).
- Read every source module of both packages, all 18 migrations, both OpenAPI
  contracts and the AsyncAPI contract; checked against spec (29 scenarios),
  design (Workflows 1–4, Data model, Integration, state machines) and
  AGENTS.md §2/§8.
- Board: read all open threads for this change (m-1628, m-1780, m-1847,
  m-1849, m-1874/1875 closed, m-1876, m-1877); replied to m-1877 (addressed
  to me); posted one message per finding (m-1938…m-1942).

## Findings

### RC-N1 — major — N+1 DSQL transactions on `GET /notification` (emailDelivery sibling)

- **File:** `services/notifications/src/notifications/notifications.py:313-321`
  (with `services/notifications/src/notifications/repository.py:738-755`)
- **Problem:** `list_notifications` opens a **separate DSQL transaction per
  row** (`repository.get_email_sibling`) to build the `emailDelivery` summary —
  up to 1001 transactions for one request at `limit=1000` on the bell UI's hot
  read surface. The design's data-model note (design.md:876) says the in-app
  row carries the delivery outcome inline and "this is what the contract's
  `emailDelivery` summary … read" — but `update_delivery_outcome` mirrors only
  `delivery_state`/`delivery_updated_at` to the in-app sibling, **not**
  `delivery_last_error`, so the response cannot read the in-app row as-is and
  falls back to the per-row query.
- **Why it matters:** AGENTS.md review checklist: "no N+1 calls to DSQL". This
  is the component's primary user-facing read path (the notification bell
  polls it); 50 transactions per default page, 1001 at max limit.
- **Suggested fix:** mirror `delivery_last_error` to the in-app sibling in
  `update_delivery_outcome` (one added set-fragment) and build `emailDelivery`
  from the in-app row itself — removes the N+1 with no contract change and no
  extra query. Add a regression pin that a list page issues exactly one
  notification query (+ the count).
- **Owner:** backend-developer · **Board:** m-1938

### RC-N2 — major — email deliveries can stick at `pending` forever (no recovery path)

- **File:** `services/notifications/src/notifications/consumer.py:210-212,287`
  + `services/notifications/src/notifications/notify.py:352-354` +
  `services/notifications/src/notifications/ops.py:240-245`
- **Problem:** the TM-2 crash-window analysis covers notification loss but not
  email-send loss. If the invocation dies between step 6 (commit) and step 9
  (send-email) — a Lambda timeout mid-batch is realistic (3 attempts × 10 s
  transport timeout × batch 10), as is a deploy/kill — then on redelivery:
  (a) marker present → ack, no effect; or (b) marker absent → reprocess, the
  unique key skips the rows, `commit_plan` returns items with
  `email_row_id=None`, and `send_emails` skips them. Either way the send is
  never retried and the row stays `pending` **forever**. Recovery is blocked:
  resend 409s anything not `failed` (`NotResendable`), so a pending-stuck
  delivery is neither auto-retried, nor failed, nor resendable, and never
  appears on the failed worklist. The sweep path has the same gap (the
  checkpoint commits atomically, so a re-run skips the task).
- **Why it matters:** spec R7 requires delivery outcomes to be recorded and
  failed deliveries to be "listed for operations and eligible for authorized
  resend — never retried forever"; a permanently-pending delivery satisfies
  neither half. The design's state machine (`Email delivery state`) has no
  transition out of a stuck pending either — a design gap the implementation
  inherited.
- **Suggested fix (implementation-side, pick one):** (a) on the dedup-skip /
  reprocess path, look up the source's pending email rows and re-run the
  bounded send for them; or (b) a bounded sweeper marks pending rows older
  than N minutes as `failed` (reason "abandoned — no automatic sender") so the
  audited resend becomes available. technical-designer should add the
  transition to the design's state machine.
- **Owner:** backend-developer · **Board:** m-1939

### RC-N3 — minor — seeded task rules declare an email channel that can never fire

- **File:** `services/notifications/src/notifications/seed.py:85,101` (with
  `services/notifications/src/notifications/resolution.py:387-406`)
- **Problem:** `task-due-owner` and `task-overdue-owner` seed
  `channels: ["in-app","email"]` with specifier `taskOwner`, but
  `_resolve_task_owner` returns `email=None` by design ("no extra call",
  design.md:1226), and `_commit_one_conn` skips the email channel when
  `recipient.email is None`. The rules promise an email that is never sent —
  and because no email row is created, there is not even a delivery record.
- **Why it matters:** not a spec violation (R5 scenarios are satisfied
  in-app), but the seed configuration is misleading: an admin sees the email
  channel enabled yet no email and no delivery record ever appears.
- **Suggested fix:** (a) drop `email` from the two seed rules' channels
  (data-only edit), or (b) resolve the owner's email via identity-access
  `GET /user/{id}` in the sweep (one bounded call per task). Align the design's
  seed-rule description either way.
- **Owner:** backend-developer · **Board:** m-1941

### RC-N4 — minor — N+1 attempt queries on `GET /notificationDelivery`

- **File:** `services/notifications/src/notifications/ops.py:185-189`
- **Problem:** `list_deliveries` calls `repository.list_attempts` per row
  inside the page transaction — up to 1000 point queries per ops worklist page.
- **Why it matters:** same N+1 class as RC-N1, lower impact (admin surface,
  single transaction, bounded).
- **Suggested fix:** batch the attempt fetch for the page's delivery ids
  (one `WHERE delivery_id IN (...)` query, grouped in Python, or a JOIN).
- **Owner:** backend-developer · **Board:** m-1940

### RC-N5 — nit bundle (4 items)

1. **Metrics dimension misuse** — `notify.py:386`, `ops.py:299`:
   `Metrics.add_dimension("outcome"/"kind", …)` per attempt inside the send
   loops; dimensions are per-execution, re-adding overwrites (Powertools warns
   "Dimension 'outcome' has already been added" — visible in the delivered test
   run) and the last value leaks into every subsequent metric of the
   invocation. Set once per execution or drop (the per-attempt metrics already
   carry the outcome).
2. **Hardcoded region** — `deps.py:93,128,144,246`: lazy boto3 clients use
   `region_name="us-east-2"` while `SesTransport` uses `config.aws_region()`.
   Harmless today (region fixed), drifts if it ever moves.
3. **Production asserts** — `ops.py:251` (`assert recipient_email is not
   None`): asserts are stripped under `-O`; raise a TMF error instead. (Same
   pattern at `notify.py:258,328`, though those guard internal invariants.)
4. **Misleading metric name** — `sweep.py:247-248`: `tasks_notified` increments
   per (task, rule) pair, not per task; rename or count distinct task ids.

- **Owner:** backend-developer · **Board:** m-1942

## What was done well

- **TM-2 ordering is exact and defended:** the consumer reads the marker
  first, writes it post-commit best-effort, treats a dedup-table read failure
  as absent (fail-open toward processing), and the DSQL unique key is the
  authoritative layer — with crash-window and marker-failure regression tests
  on both the unit and security sides.
- **Owner scoping is structural, not checked:** no recipient parameter exists
  anywhere on the user surface; every query binds the token subject; foreign
  ids 404 naturally in a single statement (no select-then-check TOCTOU); the
  security suite pins the SQL itself.
- **TMF630 discipline:** closed Pydantic create/patch models (unknown key →
  400 naming it), non-patchable `name`/`category`/`triggerKind`, required
  Idempotency-Key with replay, paging headers, `fields=` allow-lists validated
  before SQL, merge-patch content type, TMF-shaped errors throughout.
- **Security posture:** constant-time API-key compare, secrets only from
  Secrets Manager, plain-text-only email with CR/LF stripping, structural
  no-email-in-announcements guarantee, fail-closed Cedar (503, never open),
  TM-4 audit logs field names only, V-3 log sentinels pinned.
- **Sweep correctness:** checkpoint + notifications + outbox atomic per task;
  checkpoints exempt from retention (TM-3); deterministic synthetic source ids;
  UTC-day window pinned and tested at edges.
- **Tests are honest:** the first-run verdict was CHANGES_REQUESTED on a real
  defect (TEST-N1) with red pins kept until the fix landed; the harness serves
  the real router; 29/29 scenario traceability; coverage 88%/94%.

## Verdict rationale

Two major findings (RC-N1, RC-N2) → `CHANGES_REQUESTED` per the verdict rules.
Both are implementation-side fixes in `services/notifications` owned by
backend-developer; neither requires a contract change. Minors and nits are
listed for follow-up in the same pass. On re-review, verify m-1938…m-1942 are
fixed in-thread before PASS.

```handoff
status: CHANGES_REQUESTED
change: add-notification-service
stage: review-code
agent: code-reviewer
summary: Reviewed the notification-service implementation against specs, design, contracts and AGENTS.md §2/§8; re-ran all delivered suites green at HEAD (222+19+22+57). Two major findings block: an N+1 DSQL sibling-read pattern on the hot GET /notification path (the design's own inline-mirror note prescribes the fix) and a crash window that can strand email deliveries at pending forever with no recovery path (spec R7's resend guarantee does not reach that state). Two minors (seed email channel that can never fire; ops deliveries N+1) and a four-item nit bundle are listed for follow-up. The TM-2 dedup ordering, owner scoping, TMF630 discipline, security posture and test honesty are all sound.
artifacts:
  - openspec/changes/add-notification-service/factory/review-code.md
issues:
  - id: review-code-1
    severity: major
    owner: backend-developer
    detail: RC-N1 — GET /notification opens one DSQL transaction per row for the emailDelivery sibling (notifications.py:313-321, repository.py:738-755); mirror delivery_last_error to the in-app sibling and read the summary from the in-app row (board m-1938).
  - id: review-code-2
    severity: major
    owner: backend-developer
    detail: RC-N2 — email deliveries can stick at pending forever after a crash between commit and send-email (consumer.py:210, notify.py:352, ops.py:240); re-send pending rows on the dedup-skip path or sweep stale pendings to failed so audited resend recovers them (board m-1939).
  - id: review-code-3
    severity: minor
    owner: backend-developer
    detail: RC-N3 — seeded task-due/overdue rules declare an email channel that can never fire (seed.py:85,101 vs resolution.py:402); drop the channel or resolve the owner's email (board m-1941).
  - id: review-code-4
    severity: minor
    owner: backend-developer
    detail: RC-N4 — GET /notificationDelivery runs one list_attempts query per row (ops.py:186); batch the attempt fetch (board m-1940).
  - id: review-code-5
    severity: minor
    owner: backend-developer
    detail: RC-N5 — nit bundle: per-attempt Metrics.add_dimension misuse (notify.py:386, ops.py:299), hardcoded us-east-2 in deps.py seams, production asserts (ops.py:251), misleading tasks_notified metric (sweep.py:247) (board m-1942).
next: factory
```