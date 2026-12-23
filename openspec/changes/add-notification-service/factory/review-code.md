# Code review: add-notification-service

Verdict: **PASS** (re-review — all 5 prior findings verified fixed; no new findings)
Reviewer: code-reviewer · Date: 2026-12-16 · Re-reviewed at git `bad36c32`
(Original review at `4cb8fc9e`: CHANGES_REQUESTED — 2 major, 2 minor, 4 nits.
Fixes landed in `bad36c32` by backend-developer; board m-1988.)

## Summary

All five findings from the first review (RC-N1, RC-N2 majors; RC-N3, RC-N4,
RC-N5 nit bundle) are genuinely fixed in `bad36c32` — verified in the diff,
in the new tests, and by re-running every delivered suite myself (233 unit +
19 security + 57 contract incl. Schemathesis conformance + 22 simulator, all
green). The two red-line regression pins are behavior-asserting and sensitive
to regression, not vacuous. The five finding threads (m-1938…m-1942) were
verified and closed in-thread as the raiser (replies m-1997…m-2001); the
re-review request m-1988 is answered (m-2002). The design.md alignment for
the recovery transition + seed-rule description (m-1986, technical-designer)
is a documentation follow-up outside the fix agent's write scope — not a
review blocker.

## Re-review verification

- **RC-N1 (major — N+1 sibling reads on `GET /notification`) — FIXED.**
  `update_delivery_outcome` now mirrors the **full** outcome
  (`delivery_state` + `delivery_last_error` + `delivery_updated_at`) to the
  in-app sibling, unconditionally (the transition flag only gates the outbox
  event — repository.py:805-827), so a failed→failed resend still refreshes
  the mirror's `last_error`. `_notification_response` reads the in-app row's
  own mirror on all three read surfaces (list / get / mark-read); the
  per-row sibling transactions are gone; `get_email_sibling` remains a
  diagnostic accessor only. Regression pin
  `test_list_page_issues_exactly_one_notification_query_plus_count` asserts
  exactly COUNT + page SELECT and no `channel = 'email'` query — a regressed
  N+1 would add per-row queries and fail the count (sensitive). The
  pre-fix-row caveat (rows whose outcome predates the change carry no
  `last_error` mirror) is acceptable for the showcase, as noted in the
  m-1938 reply.
- **RC-N2 (major — stranded `pending` forever) — FIXED on all three
  stranding paths.** New `notify.recover_pending_sends` re-sends a source's
  rows still `pending` through the **same** bounded policy (shared
  `_send_with_retries` loop; attempt numbering continues the delivery's
  history; exhaustion → `failed` so the audited operations resend owns
  recovery; `sent`/`failed` rows never touched). Coverage: (1) consumer
  marker-present ack path — recovery before the ack, transient failures
  propagate (SQS redelivery owns the retry); (2) consumer reprocess path —
  gated on a dedup-skipped email row, runs after the send tail; (3) sweep
  checkpoint-skip path — best-effort (next hourly run retries), failure
  logged + `EmailDeliveryRecoveryFailed` metric. The sweep's synthetic
  source id in the recovery call matches the commit path's
  (`sweep:<taskId>:<category>:<dueDate>`). Tests are meaningful: each
  stranding path has a test that seeds the exact stranded state and asserts
  the send happens (zero sends without the fix);
  `test_recovery_never_touches_sent_or_failed_rows` and
  `test_recovery_exhaustion_marks_failed_for_the_audited_resend` guard
  against over-retry.
- **RC-N3 (minor — seed email channel that can never fire) — FIXED.**
  `task-due-owner` and `task-overdue-owner` declare `channels: ["in-app"]`
  with an explanatory comment; pinned by `test_task_rules_declare_in_app_only`.
  The design.md seed-rule description alignment is tracked in m-1986
  (technical-designer), a doc follow-up.
- **RC-N4 (minor — N+1 attempt queries on `GET /notificationDelivery`) —
  FIXED.** `repository.list_attempts_for_deliveries` fetches the whole page's
  attempt history in ONE `WHERE delivery_id IN (%s, …)` query — one bound
  placeholder per id generated from the count (values never interpolated,
  same shape as `insert_into`'s VALUES), grouped per delivery in Python,
  oldest first; an empty page issues no query. Pinned by
  `test_delivery_list_batches_the_attempt_fetch` (exactly one attempt query
  containing `IN` for a 2-delivery page — sensitive to a per-row regression).
  `fakedb` gained faithful `IN` support.
- **RC-N5 (nit bundle) — ALL FOUR FIXED.** (1) per-attempt
  `Metrics.add_dimension` removed everywhere (`grep add_dimension` over
  `services/notifications/src` returns nothing; the delivered test run shows
  0 "already been added" warnings); (2) the four lazy boto3 seams in
  `deps.py` use `config.aws_region()` (no hardcoded `us-east-2` outside
  config); (3) `ops.py` resend raises `RuntimeError` with a
  defensive-invariant comment instead of `assert` — rationale accepted
  (`TmfErrorKind` has no 500 member; `tmf_handler` contains unexpected
  exceptions as a TMF-shaped 500); (4) sweep `tasks_notified` counts
  distinct task ids via a set.

### Suites re-run at `bad36c32` (by this reviewer)

- `services/notifications/tests`: **233 passed** (222 + 11 new).
- `tests/security/test_notifications_security.py`: **19 passed**.
- `tests/contract/test_notifications_contract.py` +
  `test_notifications_email_capture_contract.py`: **57 passed**
  (Schemathesis conformance included).
- `simulators/email-capture/tests`: **22 passed**.

### Board

- m-1938…m-1942 (the five findings): replied in-thread with the verification
  evidence (m-1997…m-2001), verified and closed as the raiser.
- m-1988 (re-review request): answered (m-2002); the raiser (backend-
  developer) closes it.
- m-1877 (test-stage review request): already answered in the first round
  (m-1943); the raiser (test-engineer) closes it.
- m-1986 (design.md alignment): addressed to technical-designer — pending
  doc follow-up, not a review blocker.

## New findings

None. The fix diff touches only `services/notifications` (src + tests) as
declared; no contract changes; no new architecture-rule concerns (recovery
reuses the existing bounded-send policy and outbox tail; the IN clause is
parameterized; no secrets in step results or logs).

## What was done well (fix pass)

- The recovery reuses the **same** bounded-send loop rather than a parallel
  implementation — one policy, one attempt-record shape, exhaustion hands
  off to the audited resend exactly as the spec requires.
- The two red-line pins assert query *counts and shapes*, not
  implementation details — they would catch a regression on the hot read
  paths.
- Failure-propagation choices are deliberate and documented per path
  (consumer propagates → redelivery owns retry; sweep best-effort → next run
  retries), with a metric on the sweep leg.

```handoff
status: PASS
change: add-notification-service
stage: review-code
agent: code-reviewer
summary: Re-reviewed the notification-service fixes at bad36c32: all five prior findings (RC-N1/N2 majors, RC-N3/N4/N5 minors) are genuinely fixed — the N+1 sibling reads are gone with a sensitive exactly-one-page-query pin, stranded-pending recovery covers all three stranding paths through the same bounded-send policy with exhaustion handing off to the audited resend, and the nit bundle is fully addressed. Re-ran every suite green myself (233 unit + 19 security + 57 contract + 22 simulator); the 11 new tests are behavior-asserting, not vacuous. All five finding threads verified and closed in-thread; the design.md alignment (m-1986) remains a technical-designer doc follow-up, not a blocker.
artifacts:
  - openspec/changes/add-notification-service/factory/review-code.md
issues: []
next: factory
```
---

# Supplementary review: the m-2674 infra leg (b3472157) + deploy-stage infra commits

Verdict: **PASS** (one minor follow-up, RC-S1)
Reviewer: code-reviewer · Date: 2026-12-23 · Reviewed at git `95c811a8`
Scope: the security-relevant infra leg of the m-2674 fix (board m-2695) —
Foundation-cluster directory grant + `GALAXY_DIRECTORY_DSQL_*` env wiring
(commit `b3472157`), plus the two earlier deploy-stage infra commits that
were awaiting review on the same change (m-2661: `b756aad6` OC002 retry;
m-2677: `99b9d34f` + `7fa0707b` role-bootstrap GRANT fixes). Not a full
re-review of the change — the main review above stands.

## Summary

The infra leg is correct, least-privilege **relative to the design's decision
record**, and strictly additive. All four exit criteria verified:

1. **Grant scope (least privilege vs. the design record).** The synthesized
   template carries exactly three `dsql:DbConnectAdmin` statements: the
   migrations CR on the **dedicated** cluster ARN (`Fn::GetAtt
   NotificationsDsqlCluster`) and the api + command-consumer roles on the
   **Foundation** cluster ARN (`Fn::ImportValue
   Galaxy-dev-Foundation:…ResourceArn`) — no wildcards, no other holders.
   DSQL IAM actions are cluster-level; table-level scoping is not expressible
   in IAM, and the design record (design.md › "Dedicated-cluster directory
   access", m-2679) explicitly accepts the `DbConnectAdmin`-on-Foundation
   grant as the platform's existing ICA-12 posture — verified: **every other
   component's runtime roles already hold the identical grant on the same
   cluster and connect as `admin`** (grep across `infra/lib/*-stack.ts`).
   "Read-only where read suffices" does not apply: the directory provider
   also writes the `identity_audit_entry` deny/503 audit rows, and the
   Foundation cluster has no `galaxy` role (only the dedicated cluster
   bootstraps one), so `admin` is the only workable DB user. The blast radius
   is therefore identical to the delivered platform posture, not broader.
2. **Env wiring on the two Cedar-deciding functions only.** `directoryEnv`
   (`GALAXY_DIRECTORY_DSQL_HOST` = Foundation endpoint via stack import,
   `_REGION` = `this.region` (us-east-2), `_USER=admin`) is spread into
   exactly two function environments — `NotificationsCommandConsumerFunction`
   (notifications-stack.ts:560) and `NotificationsApiFunction`
   (notifications-stack.ts:672) — confirmed in the template diff (exactly two
   env blocks added). Sweep (:389) and event-consumer (:449) carry none, and
   the service code confirms they make no Cedar decisions: `authorize()` is
   called only from `rules.py`/`ops.py` (the api + command-consumer paths);
   `sweep.py`/`consumer.py` never import it. Env names match py-common's
   `directory_provider_from_env()` (db.py:229-251) exactly.
3. **TM-7(b) isolation intact.** The dedicated cluster's runtime grants stay
   plain `DbConnect` (unchanged in the diff; jest asserts consumer/sweep/seed
   hold no `DbConnectAdmin`); the migrations CR remains the sole
   `DbConnectAdmin` holder **on the dedicated cluster** (template + jest).
   The component's domain data keeps the dedicated-cluster provider; only the
   three identity-directory interactions read the Foundation cluster
   (deps.py seam, verified in the code-leg review of 8772f38a/a1680300).
4. **Tests + synth.** `npx jest test/notifications-stack.test.ts` → 18/18
   pass (re-run by me). `cdk synth Galaxy-dev-Notifications` → exit 0
   (cdk-nag clean). Template diff vs. `b3472157^` (synth'ed both ways by me)
   is **strictly additive**: +2 `DbConnectAdmin` statements, +2 env blocks,
   zero removals or modifications. The live re-deploy is UPDATE_COMPLETE and
   the task-11.2 smoke is green (deploy-report.md) — the smoke exercises the
   env+grant end to end (assignedCustomers resolves via the directory
   provider against Foundation; a missing env would fail loudly with the
   deps.py `RuntimeError`, never silently).

The two earlier deploy-stage commits are also sound: `b756aad6` adds a
bounded jittered OCC retry (6 attempts, 0.5→8 s, `SerializationFailure` only,
bound re-raises) around the idempotent `sys.wait_for_job` CALL — correct
layer (DSQL rule 2, no double retry ownership) with both transient and
exhaustion paths tested; `99b9d34f`+`7fa0707b` split the bootstrap GRANTs to
one DDL per transaction (DSQL rule 9) and drop the unsupported
`GRANT USAGE ON SCHEMA public` — validated end to end by the green smoke
(runtime `galaxy`-role DML on the dedicated cluster works). Bundle suite
re-run by me: 15/15 pass.

## Findings

### RC-S1 (minor) — the jest tests do not pin the `GALAXY_DIRECTORY_DSQL_*` env wiring

- **File:** `infra/test/notifications-stack.test.ts` (whole file — no
  assertion mentions `GALAXY_DIRECTORY_DSQL`)
- **Problem:** the grant-split tests were updated for the two-cluster
  posture, but no test asserts (a) the two Cedar-deciding functions carry
  `GALAXY_DIRECTORY_DSQL_HOST/_REGION/_USER` and (b) sweep/event-consumer do
  **not**. A future edit dropping `...directoryEnv` from the api function
  would keep the suite green.
- **Why it matters:** exit criterion 4 of the review-request asks the tests
  to assert the env wiring; today only the grant scope is pinned. The failure
  mode is loud (deps.py `RuntimeError` naming the variable) and the live
  smoke covers it, so this is regression hygiene, not a defect — hence minor.
- **Suggested fix (owner: devops-engineer):** add to the existing env
  describe block — `expect(env.GALAXY_DIRECTORY_DSQL_HOST).toBe('foundation-cluster.endpoint.example.com')`
  (+ `_REGION`/`_USER=admin`) for the `notifications.router.handler` and
  `notifications.command_consumer.handler` envs, and
  `expect(env.GALAXY_DIRECTORY_DSQL_HOST).toBeUndefined()` for the sweep and
  event-consumer envs.
- **Disposition:** listed for follow-up; does not block the archive (the
  wiring is verified in the template diff and exercised by the green smoke).

No blockers, no majors.

## What was done well

- The grant is scoped to the exact Foundation ARN via the existing
  cross-stack export — no wildcard, no new export surface, and the comment
  trail (board m-2674, ADR-0034, TM-7(b)) makes the intent auditable at the
  statement level.
- The two-cluster posture is honestly encoded in the tests: the old "exactly
  ONE DbConnectAdmin holder" assertion was *replaced* (not deleted) with the
  sharper "exactly three, one per cluster" invariant, and the migrations CR
  is asserted **not** to hold the Foundation ARN.
- Fail-loud design (missing env ⇒ `RuntimeError`, never a silent fallback to
  the dedicated cluster) means a mis-wired deploy cannot degrade into a
  wrong-cluster read.
- The deploy-stage fixes (OC002 retry, one-DDL-per-transaction, dropped
  schema-USAGE grant) each came with a regression guard and live evidence,
  and were routed on the board rather than silently bundled.
