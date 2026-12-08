# Code review: fix-event-hub-followups

Verdict: **PASS** (minors and nits only — listed for follow-up; no blockers or majors)

Reviewer: code-reviewer · Run: 2026-12-07 · Base: `a111801` on `change/fix-event-hub-followups`
Reviewed commits: `e0f2e75`, `b4a9998`, `da24e66`, `a5a302f`, `393905f`, `88c6412`, `7cc7026`, `abc4baf`, `7e0d6ed` (build + test), contract touch-up `65a282b` (task 1.1 verification).

## Summary

The change implements all three proposal legs as designed: registration is acknowledged only after a bounded two-stage activation check (rule `ENABLED` + canary observed end to end on the shared probe queue, then target swap) with a TMF-shaped 503 + full compensation on timeout (D1/ADR-0010); unregistration and both compensation paths **delete** the hub-owned rule instead of disabling it (D2/ADR-0011); the outbox sweeper reconciles orphaned hub-owned rules after the republish pass in its own containment (D3); the demo consumer skips canaries before the dedupe claim (TM-F1 build side); and the repo test hygiene (D4 root dev group + D5 unique basenames) makes a bare root `uv run pytest` collect with zero errors. Contracts are description-only as planned (redocly lint exit 0, verified), the CDK deltas match design › Security and IAM exactly (probe queue, DisableRule removal, sweeper grants, env vars), and the test suite is behavior-driven, deterministic (fake clock, scriptable fakes) and covers every error path of the new lifecycle.

Independently re-verified for this review:

| Check | Result |
|---|---|
| `uv run pytest services/event-hub/tests -q` | 192 passed |
| `uv run --with schemathesis pytest tests/contract/test_event_hub_contract.py -q` | 28 passed |
| `uv run pytest --collect-only -q` (root) | 1841 collected, 0 errors |
| `infra`: `npx jest event-hub-stack` | 26 passed |
| `services/event-hub`: ruff check + ruff format --check + mypy --strict | clean |
| `npx --yes @redocly/cli lint contracts/openapi/event-hub.yaml` | valid |
| `npx openspec validate fix-event-hub-followups --strict` | valid |

Board review-requests answered in-thread: m-0318 (infra 5.1), m-0321 (build 1.1–4.1), m-0322 (tests 6.1/6.3/6.4). The risky spots named there were each checked (details below).

## Correctness against specs and design

- **Spec delta (all 8 scenarios):** each maps to a passing test in `factory/test-report.md`'s matrix; I spot-checked the mappings against the actual test bodies (`test_canary_matches_the_derived_pattern` uses a real minimal pattern matcher, not field equality; `test_register_activation_timeout_compensates_and_leaves_nothing` asserts rule DELETED + queues deleted + row retired; `test_activation_timeout_does_not_consume_the_idempotency_key` drives the real handler through the idempotency gateway and proves same-key retry converges with two inserts).
- **D1 activation:** one `time.monotonic()` deadline; stage A capped at 5 s at 0.5 s intervals; stage B long-polls (`WaitTimeSeconds=5`, `VisibilityTimeout=5`, `MaxNumberOfMessages=10`) with marker discrimination (`detail.canary == true` AND `detail.subscriptionId == <id>`); non-matching messages left to the 5 s visibility timeout — exactly as designed. The zero-budget contract test cannot mask a stage-A hang: stage A executes `describe_rule` once *before* the deadline check.
- **D2 rule removal:** `delete_delivery_rule` passes `EventBusName` (test-eh-3 lesson), treats `ResourceNotFoundException` as success; unregister derives the rule name from the row or re-derives from `consumer_id` for stranded rows; `DisableRule` is gone from code, protocol, IAM and tests.
- **D3 reconciliation:** paginated `ListRules` with the hub prefix, `owner=event-hub` tag gate, grammar-checked consumer id, consumer-scoped parameterized active-row lookup (reuses `idx_event_subscription_consumer`), per-rule containment, runs after the outbox loop in its own try/except. The design's race argument holds: the row is inserted before the rule exists, so any existing rule always has an active row to find.
- **Canary synthesis:** mirrors `derive_rule_pattern` precedence field-for-field (table-driven proof), built as a JSON structure from validated values (injection test included), carries only the marker + match fields — no PII/secrets.
- **IAM/CDK:** the API function's events statement adds `DeleteRule`+`RemoveTargets` and removes `DisableRule`; the sweeper gains exactly `ListRules` (bus ARN), `ListTagsForResource` (tag-check ARN form), `DeleteRule` (both forms, hub namespace); probe queue mirrors the demo-queue policy + SSL deny, no DLQ with a documented SQS3 ack, name collision-proof by grammar (underscore invalid in the consumer grammar).
- **Test hygiene (D4/D5):** root dev group + `[tool.uv.sources]` workspace sources exactly per design; renames complete (root collect 0 errors, per-workspace runs unchanged); `memstore.py` and `infra/lambda/*/tests/test_seed.py` correctly left as-is.

## Findings

| Id | Severity | File:line | Owner |
|---|---|---|---|
| CR-1 | minor | `services/event-hub/src/event_hub/provisioning.py:635` | backend-developer |
| CR-2 | minor | `services/event-hub/src/event_hub/provisioning.py:14,155-166` | backend-developer |
| CR-3 | nit | `services/event-hub/src/event_hub/subscriptions.py:246` | backend-developer |
| CR-4 | nit | `infra/lib/event-hub-stack.ts:706-710` | devops-engineer |
| CR-5 | nit | `services/event-hub/src/event_hub/subscriptions.py:94` + `provisioning.py:125,357` | backend-developer |

### CR-1 (minor) — `verify_activation` ignores the `put_events` response; a rejected canary burns the full window

`provisioning.py:635` calls `events.put_events(entries=[entry])` and never inspects `FailedEntryCount` / `Entries[].ErrorCode`. EventBridge rejects entries whose `DetailType` exceeds 128 chars — and `validate_query` allows `eventType` values up to 256 chars (`MAX_QUERY_VALUE_LENGTH`), so `galaxy.eventhub.canary.<X>` exceeds the limit for `eventType` values over ~104 chars (same class for `Source` with a long `component`/`source` value). A rejected canary is delivered nowhere, so stage B silently polls until the 20 s deadline and the client gets a `DeliveryActivationTimeout` 503 after 20 s instead of a fast, diagnosable failure. The failure is loud (not a silent miss), and the underlying 256-vs-128 validation gap is pre-existing, so this is a minor — but the new code adds the failure surface. **Fix:** after `put_events`, if `FailedEntryCount > 0` (or any entry carries an `ErrorCode`), log it and raise the activation error immediately (or a validation 400); optionally tighten the `eventType`/`component`/`source` value bound to EventBridge's 128-char limit in a follow-up. Board: challenge to backend-developer.

### CR-2 (minor) — stale docstrings contradict D2/ADR-0011

`rule_name_for`'s docstring (`provisioning.py:155-166`) still says unregister "disables the existing rule" — this change made it *delete*; and the module docstring (`provisioning.py:14`) still names the rule `galaxy-eventhub-rule-<subscriptionId>` while `rule_name_for` produces `galaxy-eventhub-<consumerId>`. Both wordings predate the change, but the change edited these very docstrings (the retirement-ordering paragraph) and switched disable→delete, leaving them self-contradictory for the next reader. **Fix:** one-line docstring corrections. Board: challenge to backend-developer.

### CR-3 (nit) — the activation deadline bypasses the `_monotonic` test seam

`subscriptions.py:246` computes `deadline = time.monotonic() + config.activation_budget_s()` with the bare clock, while `verify_activation` uses the monkeypatchable `provisioning._monotonic()` seam. The timeout tests work only because budget=0 makes the deadline already-past on the real clock; a future test that advances the fake clock through a non-zero budget would desynchronize the two clocks. **Fix:** route the deadline through the same seam (or pass a clock into `register_listener`).

### CR-4 (nit) — misleading probe-queue comment in the stack

`infra/lib/event-hub-stack.ts:706-710` says the probe queue carries `owner=event-hub` because "the hub owns it and may delete it on registration compensation" — no code path ever deletes the probe queue (`_compensate` deletes only the provisioning record's delivery queue + DLQ; the probe queue is CDK-managed). The tag itself is right (ownership marker); the comment overstates. **Fix:** correct the comment.

### CR-5 (nit) — small duplication

`_SELECT_ACTIVE_BY_CONSUMER` is defined identically in `subscriptions.py:94` and `provisioning.py:125`; `ensure_rule` carries an unused `target_id: str = "probe"` default (the only caller passes it explicitly). **Fix:** hoist the SQL to one module constant; drop the default.

## Observations (not findings)

- **Worst-case latency margin:** stage B's final long poll can overshoot the 20 s deadline by up to `WaitTimeSeconds` (5 s), and compensation adds a few hundred ms — worst case ~26 s against the 29–30 s API Gateway/Lambda limit. Inside budget with thin margin; acceptable at showcase volumes, worth remembering if the budget is ever raised.
- **Pre-existing benign window:** if the provisioning-record persist succeeds but the response read-back (`_load_subscription`) fails, the client's same-key retry hits the 409 guard while the registration is in fact active (listable). Pre-existing delivered pattern, failure mode benign (409 + `GET /hub?state=active` resolves it); not introduced by this change.
- The design-wording corrections from the security review (m-0313 canary isolation claim, m-0314 residual-window note) remain owned by technical-designer; the build-side TM-F1 fix (task 4.1) is implemented and tested as required.

## What was done well

- The compensation path is a single, well-documented funnel (`_compensate`) covering provisioning, verification-window and persist-window failures, with the rule deleted (never disabled) on every path and the idempotency key provably not consumed (handler-level test through the real gateway).
- The canary design is genuinely end-to-end proof (pattern-mirroring synthesis + marker discrimination under concurrent registrations), and the test suite proves it with a real pattern matcher and a fake clock rather than implementation echoes.
- The CDK deltas are exactly the designed least-privilege shape, with `DisableRule` removed everywhere (code, protocol, IAM, stack tests) and documented cdk-nag acknowledgments.
- The test-hygiene work (D4/D5) is complete and verified: root collect went 31 errors → 0 with per-workspace runs untouched.

---

# Re-review addendum: post-review defect fixes

Verdict: **PASS** — no new findings (no blockers, majors, minors or nits).

Reviewer: code-reviewer · Run: 2026-12-07 · HEAD: `565f987` on `change/add-party-account` (the defect-fix commits merged in via `9d98f2b`/`cfaa14c`/`a4fc6e9`; source files at HEAD are byte-identical to the fix commits — `git diff <fix> HEAD` on the four touched modules is empty).

Scope: ONLY the four post-review defect fixes (`d21cee7` DEF-6.2-1 + DEF-6.2-2, `4be7462` DEF-6.2-3, `16bc49a` DEF-6.2-4). The original change is not re-litigated (already PASSed above).

## DEF-6.2-1 — deferred queue deletion + 503 backstop (`d21cee7`) — CORRECT

- **No queue leak:** the retire UPDATE (`subscriptions.py:123`) sets `state='retired'` and `retired_at=now()` atomically, so the reclaim candidate predicate (`retired_at < cutoff`) can never miss a retired row; hub-owned retired rows with no active registration are always eventually reclaimed (LIMIT 100 per minute-sweep bounds each pass). `delete_hub_queues` tolerates already-gone queues (`QueueDoesNotExist` = success), and per-row failures are contained + metriced (`QueueReclaimFailures`) + retried next sweep — a transient SQS outage delays, never strands.
- **Idempotent and race-safe:** ordering is DELETE-then-claim (the reverse would strand queues — a claim whose delete failed would leave no row pointing at them); the claim is a guarded UPDATE (`WHERE id=%s AND state='retired' AND queue_name IS NOT NULL`); concurrent sweeps double-delete harmlessly. The one residual race (re-registration landing between the candidate SELECT and the delete) is documented in the docstring as accepted: millisecond window, requires retirement older than the grace period, and converges via the 503 backstop on the consumer's next registration attempt.
- **Grace period:** default 300 s, clamped ≥ 61 s (above SQS's 60 s name cooldown), delivered int-guard style consistent with the existing `_sweep_delay_seconds` pattern; all four parse paths unit-tested.
- **503 backstop is TMF-shaped:** `TmfApiError(DOWNSTREAM_UNAVAILABLE, reason="QueueNameInCooldown")` → 503 (py-common maps the kind to the status string; `code == "503"` asserted), both wire-code forms handled (`QueueDeletedRecently` + `AWS.SimpleQueueService.`-prefixed), and the `QueueNameExists`/pre-provisioned reuse path is proven unaffected by a dedicated test.
- **Tests are behavior-driven:** reclaim timing + claim + candidate-predicate shape, per-row containment (failed row NOT claimed), reclaim-SELECT containment, grace clamping, unregister asserts zero DeleteQueue calls with both queues still present; integration checks 1/3 moved with the behavior.

## DEF-6.2-2 — per-table sweep containment (`d21cee7`) — CORRECT

`_sweep_table` is wrapped per table in its own try/except: a failure (e.g. `UndefinedTable` for a not-yet-deployed registry entry) is logged + metriced `TableSweepFailures` and the loop continues; queue reclaim and D3 reconciliation (which sit after the loop) still run and the invocation never errors. The test registers the missing table FIRST and proves the valid table after it is still swept AND the orphan rule is still deleted — exactly the crash mode DEF-6.2-2 described.

## DEF-6.2-3 — IAM: ListRules form + SQS reclaim grants (`4be7462`) — CORRECT, least-privilege

- `events:ListRules` split into its own statement on `rule/<bus>/*` — the exact ARN form EventBridge evaluates against (the bus-ARN grant never matched; real-AWS AccessDenied confirmed the fix live, board m-0454).
- The SQS reclaim pair (`sqs:GetQueueUrl` + `sqs:DeleteQueue`) on `arn:aws:sqs:<region>:<account>:galaxy-eventhub-*` covers both the delivery queue and its `-dlq` (both names derive from the same prefix); no send/receive/attribute/tag writes. `GALAXY_QUEUE_PREFIX` is pinned to the same `QUEUE_PREFIX` constant in the stack, so the runtime prefix and the IAM namespace cannot drift.
- `service_ordering_outbox` stays in the registry with justification (the table exists — Galaxy-dev-ServiceOrdering deployed); per-table containment (DEF-6.2-2) covers any not-yet-deployed entry (e.g. `party_account_outbox` rode the party-account merge).
- Stack tests updated for the split statement + new grant; re-ran: `event-hub-stack` 26/26, full infra jest 278/278.

## DEF-6.2-4 — `ResourceARN` parameter fix (`16bc49a`) — CORRECT

- Verified against the AWS API reference (EventBridge `ListTagsForResource`: `ResourceARN`, Required: Yes) — not from memory.
- **Sibling check:** repo-wide grep for `ResourceArn=` finds zero occurrences in code (only comments/docs/board); the only EventBridge tagging call in the codebase is the fixed adapter method (`provisioning.py:879` goes through the snake_case protocol, translated by the adapter). No other service/package/simulator makes tagging calls.
- Regression tests are the right shape: the moto-backed test drives the adapter over a real boto3 client so botocore's own parameter validation pins the spelling offline, and the D3-path test asserts the recorded kwargs on the real adapter. Both fail against the old code (per the commit).

## Re-verified for this addendum

| Check | Result |
|---|---|
| `uv run pytest services/event-hub/tests -q` | **206 passed** (see environment note) |
| `services/event-hub`: ruff check + ruff format --check | clean |
| `services/event-hub`: mypy --strict | 2 pre-existing pydantic-stub notes (`HubCreate` BaseModel subclass) — untouched by the fixes, present at the prior review's HEAD |
| `infra`: `npx jest event-hub-stack` / full `npx jest` | 26/26 · 278/278 |
| `git diff <fix-commit> HEAD` on the four touched modules | empty (merge preserved the fixes byte-for-byte) |
| Conflict-marker grep across merged files | clean |

**Environment note:** the first suite run in this worktree showed 3 failures in `test_deps.py` (`UnknownServiceError: 'events'/'sts'`) — the worktree venv's botocore data directory was pruned to dynamodb/xray only. Reinstalling botocore (`uv sync --reinstall-package botocore`) restored the full service models and the suite went 206/206, confirming the failures were environmental, not code.

## Board

- `threads --open --to code-reviewer`: none. The review-request **m-0559** (devops-engineer, cumulative-merge review) was addressed to code-reviewer but not surfaced by the `--to` filter; verified and answered in-thread (m-0561), resolved: no conflict markers, event-hub-stack.ts union correct for the defect-fix scope, jest 278/278, runbook 3j/3k cross-refs consistent.
- No open finding threads from this re-review (no findings).

## What was done well (defect fixes)

- The deferral is the right fix for the cooldown class of bug: it removes the failure instead of retrying around it, keeps the 503 backstop as defense-in-depth, and documents the one residual race honestly with its convergence argument.
- The reclaim pass reuses delivered patterns exactly (int-guard env parsing, parameterized cutoff, per-row containment, delete-then-claim ordering rationale in the docstring).
- DEF-6.2-4's regression tests close the exact gap that let the bug through (hand-written fakes that never touch botocore parameter validation) — the moto test makes the class of bug unrepeatable offline.
