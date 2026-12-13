# Security code review: add-orchestration

Mode: `code` (post-test, Stage 9). Full STRIDE verification of every row of
`factory/threat-model.md` (TM-ORCH-01…23 + the §4 Galaxy-specific checks)
against the delivered code, per AGENTS.md §8.6 and the handoff's explicit
verification list.

**Files reviewed:** `services/orchestration/src/orchestration/` (router.py,
reads.py, commands.py, item_execution.py, coordinator.py, sweeper.py,
repository.py, events.py, domain.py, m2m.py, hub_client.py, deps.py, config.py,
plan_builder.py, catalog_client.py, upstream_client.py),
`infra/lib/orchestration-stack.ts`, `infra/lib/integration-hub-stack.ts`
(additive entries), `infra/lib/identity-stack.ts` (additive entries),
`infra/lib/constructs/galaxy-durable-function.ts`, `infra/bin/galaxy.ts`
(wiring), `tests/security/test_orchestration_security.py`, and the design's
Security and IAM / D14 / control-callback-validation sections.

## Verdict

**PASS (re-verification 2, 2026-12-12)** — SEC-R2-01 / m-1288 is **resolved**
(commit 85158f06): both router and coordinator control-callback grants are now
scoped to `function:galaxy-dev-orchestration-plan-item:*` (d560630e shape —
fixed function name, version/path wildcard only, no `lambda:InvokeFunction`),
and the deploy smoke's new LEG6 leg proved the version-qualified control-
callback path delivers end to end (`control_callback_delivered: true`, item
`cancelled`). No other open findings. Verdict history: initial review PASS
(pre-deploy) → re-verification 1 CHANGES_REQUESTED (SEC-R2-01/m-1288) →
re-verification 2 PASS (m-1288 resolved) → re-verification 3 PASS
(post-deploy commits, m-1415 — see below). OBS-2 (non-blocking) and the
board-hygiene red-flag (m-1203, factory) remain recorded.

**Re-verification 3 (post-deploy, 2026-12-13, board m-1415) — PASS.** The four
post-verdict commits were re-checked against §8.6; no new finding:

- **a8862b3d (m-1292, stub bounded inline callback retry + 2xx-only
  completion):** bounded — 3 attempts, 0.5/1.0 s backoff, 10 s total budget
  (integration-hub-stub `handler.py` `_deliver_callback`), so **no delivery
  amplification** (≤ 3 posts per callback, inline). Logs carry only
  `callbackUrl`/`attempts`/`status` — **no secret, no signed header, no
  payload** (the HMAC signature and the callback secret are never logged).
  Completion flips only on a 2xx (fail-visible, not fail-silent). The stub's
  test uses a monkeypatched fake secret (test fixture, not a credential).
- **d6b42e47 (m-1353, 20 s cold-chain read budget):** read timeout 5 s → 20 s
  on the catalog/upstream clients only; URLs remain fixed stack configuration
  (**no SSRF surface**), no retries added, bounded response kept. No security
  surface — confirmed.
- **e5f75e79 (deploy-time coordinator warm-up CR):** least-privilege — the
  warm-up role holds `lambda:InvokeFunction` on the **coordinator ARN only**
  (no SQS, DSQL, Secrets Manager, VP; orchestration-stack.ts warm-up
  `policyStatements`); best-effort (invoke failures absorbed, never fail the
  deploy); invokes an **empty batch** (`{"Records": []}`, the handler's no-op
  path) and carries **no secrets**; the warm-up provider joins the framework
  cdk-nag acknowledgment list.
- **eab0f095 (task 8.4 real-AWS suite, tests/integration/test_orchestration_dev.py):**
  secrets read from **Secrets Manager at run time** (`_user_token` →
  `get_secret_value`; only secret *names* hard-coded) — **no hard-coded
  credential** (grep for password/token/JWT/AKIA/private-key literals clean in
  the suite and test-report.md; tokens stay in-memory module fixtures, never
  logged or written). **TM-03 URL guard** refuses any non-https / non-`execute-api.us-east-2`
  API URL before the call. Auth legs assert the TMF error shape (non-empty
  `code`+`reason`) — tokenless → 401, customerProjectManager → 403 on reads
  **and** commands, order-operations → 200 (real Cedar). The control-callback
  leg is consistent with TM-ORCH-03/SEC-R2-01 (cancel on the version-qualified
  resource → `cancelled`). Teardown reverts the stub registry in `finally`;
  each test seeds throwaway state; no production code or shared fixture mutated.

Verification runs performed for this review:

- `uv run pytest tests/security/test_orchestration_security.py` — **39 passed,
  1 skipped** (the skip is the real-Cedar leg, which needs `cedarpy`; the
  deploy smoke exercises the real Cedar decisions — orchestration-stack.ts:166-170).
- `uv run pytest services/orchestration/tests` — **509 passed**.
- `npm audit --omit=dev` — **0 vulnerabilities**.
- `uvx pip-audit` over the exported workspace dependency set — **no known
  vulnerabilities**.
- `npx cdk synth Galaxy-dev-Orchestration Galaxy-dev-IntegrationHub
  Galaxy-dev-Identity` — **exit 0** with the `cdk-nag` v3 `AwsSolutionsChecks`
  plugin active (infra/bin/galaxy.ts:55) and the region/tag aspects: **0 nag
  violations** (the documented `Validations.of` acknowledgments — APIG4
  handler-side auth, SQS4 internal DLQ, L1 Python 3.13, IAM4 basic/durable
  execution role, IAM5 secret-path trailing wildcards, Scheduler target role —
  all carry written reasons, orchestration-stack.ts:750-861).
- Secrets grep `git grep -nE "(api[_-]?key|secret|password|token)\s*[:=]"` over
  the changed files — **clean**: the only hits are test sentinels
  (`test_events.py:436`, `workflows/test_item_execution.py:303`,
  `test_orchestration_security.py:822` — deliberate leak-detection fixtures).
  No secret value, no hard-coded credential, no secret in any env var (only
  `GALAXY_M2M_SECRET_NAME` — the secret *name*).
- No `eval`/`exec`/`subprocess`/`pickle`/`yaml.load` anywhere in
  `services/orchestration/src/`.

## Threat-model rows verified (file:line evidence)

### TM-ORCH-01 — reads gated by `viewOrchestrationData` (major, resolved)

**Verified.** All 8 read handlers call `_authorize_view`
(reads.py:167-177 — one fail-closed Cedar decision per read) and are wired as
full `tmf_handler`s with `auth=config.auth_config()` (reads.py:650-696). The
router dispatches every read route to those handlers (router.py:112-170);
authentication is required-by-default in every per-route `tmf_handler`, so no
route bypasses the gate (router.py:42-45, 188-206). Cedar: the
`viewOrchestrationData` grant is **order-operations + integrationEngineer only,
customerProjectManager deliberately absent** (identity-stack.ts:323-326), with
the action schema User-only over the four resource types
(identity-stack.ts:1004-1009). Fail-closed: `galaxy_common.policy.authorize`
raises 403 on deny and 503 `PolicyServiceUnavailable` when no decision can be
produced (packages/py-common/src/galaxy_common/policy.py:219-226). Tests:
`test_a_customer_pm_is_forbidden_on_every_read_with_no_data`,
`test_a_policy_unavailable_fails_closed_503_on_both_gates`
(test_orchestration_security.py:293, 348).

### TM-ORCH-02 — command-queue producer trust (major, resolved)

**Verified.** Each delivery queue (three, one per hub consumer registration — m-1253/m-1259)
carries a resource policy with `sqs:SendMessage` **only** for
`events.amazonaws.com`, conditioned on `aws:SourceAccount` == this account
**and** `aws:SecureTransport: true` (orchestration-stack.ts:481-491), plus an
explicit **Deny of all `sqs:*` over non-TLS** for any principal
(orchestration-stack.ts:495-503). No user-facing or
cross-service principal can produce. The consumer fails closed: dedupe claim
before any side effect (coordinator.py:130-151), state guards + OCC in the
repository, malformed envelope = permanent reject (coordinator.py:173-198).
Test: `test_e_queue_policy_producer_trust_invariant`
(test_orchestration_security.py:877).

### TM-ORCH-03 — forged/replayed system callback (minor, resolved)

**Verified.** Orchestration exposes **no** public callback endpoint — the only
HTTP surface is the TMF701 API (orchestration-stack.ts:397-401). System
callbacks are hub-owned (HMAC, delivered). Control callbacks are internal
Lambda IAM: `SendDurableExecutionCallbackSuccess/Failure` granted to the
router and coordinator **on the plan-item function ARN only**
(orchestration-stack.ts:414-422 router, :584-592 coordinator after 85158f06 —
scoped to `function:galaxy-dev-orchestration-plan-item:*`, no InvokeFunction).
The plan-item function itself holds
**no** `SendDurableExecutionCallback*` (orchestration-stack.ts:321) — it is
the waiter.

**Re-verification (deploy-stage fix, commit d560630e; board m-1283/m-1284).**
The deploy smoke (10.2) exposed that the hub's durable completion targets the
**version-qualified** durable-execution resource
(`function:<name>:<version>/durable-execution/<execution>/<callback>` — the
`live` alias resolves to a new version on every deploy), so the original
bare-ARN grant failed IAM exact-match (AccessDeniedException → hub /invoke 500).
The delivered grant (integration-hub-stack.ts:410-431) is now
`arn:aws:lambda:<region>:<account>:function:galaxy-dev-orchestration-plan-item:*`
— re-verified against the four criteria:

1. **The scoped wildcard cannot reach any other function.** The resource ARN's
   `function:<name>` prefix is the literal, fixed
   `ORCHESTRATION_PLAN_ITEM_FUNCTION_NAME = 'galaxy-dev-orchestration-plan-item'`
   (integration-hub-stack.ts:145, 278-280); the `:*` suffix covers only
   version/path segments of that one function — no other function's ARN can
   match it.
2. **The hub's execution role still holds no `lambda:InvokeFunction`** — the
   statement's actions are exactly `SendDurableExecutionCallbackSuccess` +
   `SendDurableExecutionCallbackFailure` (integration-hub-stack.ts:415-419).
3. **The plan-item function holds no `SendDurableExecutionCallback*`** —
   unchanged (orchestration-stack.ts:321); it is the waiter.
4. **The bare ARN for the hub_caller registry row is unchanged** —
   `GALAXY_HUB_CALLER_FUNCTION_ARN: orchestrationPlanItemFunctionArn` (the bare
   ARN, integration-hub-stack.ts:649); the wildcard exists only at the IAM
   grant site.

The design's "no wildcard" note is narrowed to "no wildcard beyond the
plan-item function's version/path" (m-1285 raised by devops-engineer).
`npx cdk synth Galaxy-dev-IntegrationHub Galaxy-dev-Orchestration` — exit 0
with cdk-nag active (the new wildcard is covered by the documented IAM5
acknowledgments, integration-hub-stack.ts:793-797). The hub's grant remains
ARN-scoped to one function; the finding stands resolved.

### TM-ORCH-04 — forged control callback (minor, resolved)

**Verified.** Every callback payload is parsed against closed Pydantic models
(`ResultCallback`/`ControlCallback`, item_execution.py:103-131) and
`assert_no_secrets` runs before any logging (item_execution.py:573, 902).
Control commands are re-validated by `domain.validate_control` against the
execution's own phase + PONR position on receipt
(item_execution.py:579-599 wait-for-completion, 911-922 wait-for-operator);
invalid = no-op + audit, never a state change. The rule table
(domain.py:631-637) matches the pinned design: cancel/compensate/amend/skip
require pre-PONR; amend only in wait-for-completion; retry only in
wait-for-operator; unknown commands rejected, never guessed (domain.py:670-672).

**Re-verification note (2026-12-12, TM-ORCH-03 deploy fix d560630e):** the
router/coordinator grants that DELIVER these control callbacks were briefly on
the bare plan-item function ARN — the same resource-form gap m-1283 fixed for
the hub. Raised as SEC-R2-01 / board red-flag m-1288 (owner devops-engineer);
**resolved by commit 85158f06** (both grants scoped to
`function:galaxy-dev-orchestration-plan-item:*`, no InvokeFunction) and proven
end to end by the smoke's LEG6 control-callback leg (`control_callback_delivered:
true`). See the Findings section.

**ORCH-DEFECT-1 fix verified** (commit be0defc9 + b9f313e4): the amend leg
re-runs `load-context` against the amended plan, refreshes the input
fingerprint and re-invokes + re-waits with `reentry+1` (item_execution.py:630-672);
the retry leg re-runs from the failed step with a fresh attempt and idempotency
key (item_execution.py:690-708); the invalid-control re-entry keeps a stable
wait name (item_execution.py:544-559). Thread m-1184 closed; the security
suite's TM-ORCH-02 leg (`test_c_invalid_control_command_is_noop_and_item_keeps_waiting`,
test_orchestration_security.py:583) stays green.

### TM-ORCH-05 — PONR TOCTOU (major, resolved)

**Verified.** The execution is the authoritative state machine: `validate_control`
check order terminal → PONR → phase (domain.py:674-682); `past` is the
monotonic fact, `at` is the current step being the PONR-flagged step
(domain.py:563-575). The coordinator's pre-send check is explicitly an
optimization (coordinator.py:528-531 comment; commands.py amendment path
raises the TMF-shaped 409 `AmendmentRejectedPastPONR` for the API surface,
commands.py:939-945). A cancel/amend landing after PONR can never run a saga:
the execution rejects it and the item keeps waiting (or finalizes in fallout —
see OBS-2). Test: `test_c_control_rule_table` (90-cell matrix) +
`test_c_invalid_control_command_is_noop_and_item_keeps_waiting`.

### TM-ORCH-06 — event payload tampering / envelope validation (minor, resolved)

**Verified.** `KNOWN_EVENT_SOURCES` pins the five contracted types to their
expected `source` URNs (coordinator.py:87-95); `_validate_envelope` rejects
unknown types, mismatched sources, missing `data`/`eventId` as
`PermanentReject` — logged + acked, never executed, never retried
(coordinator.py:173-198, 625-683). **Events are triggers, not data sources —
including the coordinator's own events:** the own-item-event branch uses the
subject only as a lookup key and re-reads the item + plan + all items from
DSQL before any transition (coordinator.py:596-624 `_advance_item_event`).
Test: `test_b_wrong_source_for_registration_is_permanent_reject`,
`test_b_spoofed_event_payload_drives_no_transition`
(test_orchestration_security.py:410, 449).

### TM-ORCH-07 — amendment double-application

**Verified.** `last_applied_revision_ref IS DISTINCT FROM %s` guard
(repository.py:111-112) + unique `(plan_id, revision_ref)` (migration schema,
test_migrations) + OCC-guarded `generation + 1`; sync/async share one result.

### TM-ORCH-08 — mass assignment

**Verified.** No PATCH surface; every command body is a closed Pydantic schema
(`_validate_body`, commands.py:926-971); `fields=` is post-query projection
only. Test: `test_f_mass_assignment_is_400_naming_the_key_and_stores_nothing`
(test_orchestration_security.py:985).

### TM-ORCH-09 — SQL injection

**Verified.** Every statement is a fixed literal with `%s` placeholders
(repository.py:11-16, 82-183); the f-strings interpolate only module-level
column-list constants, never request data. UUID path ids are validated
(reads.py:189-198 — malformed = TMF 404, never echoed into SQL); paging is
validated, never silently clamped (reads.py:201-219). Tests:
`test_f_hostile_filter_never_reaches_sql_text`, `test_f_hostile_fields_…`,
`test_f_hostile_paging_…`, `test_f_hostile_path_id_404_never_in_sql`
(test_orchestration_security.py:922-961).

### TM-ORCH-10 — repudiation

**Verified.** Fallout actions carry `Idempotency-Key` (required,
commands.py:1051-1053) + `action_comment` (audited,
commands.py:750-761); revision diffs stored in `orchestration_plan_revision`;
every event carries `correlationid` (events.py:286-292 via py-common
`build_envelope`).

### TM-ORCH-11 — secrets in step results / callback payloads / logs / events

**Verified (all four redaction paths).**

1. `external_refs` — `assert_no_secrets` **before** the item row is updated
   (item_execution.py:748-749).
2. Callback/result payloads — `assert_no_secrets` before any logging
   (item_execution.py:573 wait-for-completion, 902 wait-for-operator).
3. Fallout payload — redacted reason + `assert_no_secrets` before insert
   (item_execution.py:820-829).
4. Event envelopes — `assert_no_secrets` on the FULL envelope before the outbox
   row is written, fail closed (packages/py-common/src/galaxy_common/events.py:291-295);
   idempotency responses guarded too (packages/py-common/src/galaxy_common/idempotency.py:418-430).

The M2M secret is read from Secrets Manager at run time, never logged, cached
or echoed; the token-exchange error path names only the exception type
(m2m.py:73-106). Tests: `test_d_sentinel_in_external_ref_never_persisted_or_logged`
(test_orchestration_security.py:730), `test_events.py` sentinel caplog tests.

### TM-ORCH-12 — model API keys

**N/A** — no agents, no model profiles in this change (confirmed: no agent
code in the change's file set).

### TM-ORCH-13 — error leakage

**Verified.** TMF `Error` schema throughout; no field carries exception text
(commands.py error mapping; m2m.py:97-98 — the request body carries the client
secret, so it is never echoed); contained 500s.

### TM-ORCH-14 — command/read flood

**Verified (accepted).** Stage throttle rateLimit 100 / burstLimit 50
(orchestration-stack.ts:337); Cognito JWT required on every route; commands
gated by Cedar fail closed.

### TM-ORCH-15 — poison messages

**Verified.** Malformed envelope = permanent reject (coordinator.py:173-198,
670-683 — logged + acked, no DLQ loop); `maxReceiveCount` 5 → DLQ
(orchestration-stack.ts:424); dedupe claim released on transient failure
(coordinator.py:154-165).

### TM-ORCH-16 — retry storms

**Verified.** Layered retries, never doubled: the coordinator classifies
permanent (400/403/404/409 envelope/business) vs transient (redelivery)
failures (coordinator.py:33-35, 625-631); step retries live inside the
execution; upstream report 409s are retried via redelivery, never fatal.

### TM-ORCH-17 — SSRF

**Verified.** All outbound system traffic goes through the hub; the hub client
base URL is fixed stack configuration (`GALAXY_HUB_URL`), validated as an
absolute http(s) URL at construction and **never derived from request data**
(hub_client.py:6-7, 95-102). Orchestration holds no endpoint configuration of
its own (orchestration-stack.ts:244-247, 486-492 — all URLs are stack props).
The hub's delivered SSRF guard is the outbound control.

### TM-ORCH-18 — over-privileged execution roles

**Verified.** Per-function grants match the design table exactly:

- router: DSQL + VP `IsAuthorized` on the actual store ARN + five idempotency
  verbs + `SendDurableExecutionCallback*` scoped to
  `function:galaxy-dev-orchestration-plan-item:*` (orchestration-stack.ts:414-422
  after 85158f06; no InvokeFunction) + scoped secret read; **no
  `events:PutEvents`**.
- coordinator: DSQL + five verbs on both tables + alias `grantInvoke` +
  callback grants scoped the same way (orchestration-stack.ts:584-592 after
  85158f06; no InvokeFunction) + scoped secret read; no `events:PutEvents`.
- plan-item: durable role policy + DSQL + `lambda:InvokeFunction` on **its own
  alias only** (deterministic self-invoke ARN, orchestration-stack.ts:307-309)
  + scoped secret read; **no `SendDurableExecutionCallback*`**
  (orchestration-stack.ts:321).
- sweeper: DSQL + alias invoke + scoped secret read (orchestration-stack.ts:681+).
- migrations: DSQL only (orchestration-stack.ts:744+).
- hub-registration: secret read only (orchestration-stack.ts:798+).

`cdk synth` exit 0 with cdk-nag active — clean.

### TM-ORCH-19 — report grants

**Verified.** Named-Client permits bound to the orchestration M2M client id —
`permit(principal == Client::"<id>", action == manageServiceOrder/manageProductOrder, resource)`
(orchestration-stack.ts:187-193) — **never a blanket `principal is Client`**.
The publish binding is pinned to `context.sourceComponent == "orchestration"`
(orchestration-stack.ts:175-178). Test:
`test_e_report_grants_are_named_client_never_blanket`
(test_orchestration_security.py:856) — another component's M2M client is denied
the report path.

### TM-ORCH-20 — prompt injection / agent overreach

**N/A for this change** (no agents delivered); the carry-forward (future
orchestration/fallout agent gated by `orchestrationCommand` + confirmation
turns + untrusted-output rule) is recorded in the threat model and stands.

### TM-ORCH-21 — event payload spoofing on the bus

**Verified.** Publication goes only through the hub publish boundary with the
dedicated publisher bound to `sourceComponent == "orchestration"`
(orchestration-stack.ts:175-178); no function holds `events:PutEvents`
(orchestration-stack.ts:388-389, 547); consumers dedupe on `eventId`
(coordinator.py:130-151).

### TM-ORCH-22 — DLQ replay safety

**Verified.** Dedupe on `eventId` (7-day TTL, coordinator.py:80-81) + state
guards (`UPDATE … WHERE state = %s`, repository.py:147-149) + OCC + idempotent
execution names (`<planItemId>-g<gen>-a<attempt>`) + hub idempotency keys
(`<planItemId>-a<attempt>`) make any replay effect-free; the sweeper's
re-invoke of unconfirmed starts is safe against duplicate
`DurableExecutionAlreadyStarted` (sweeper.py:13-16, 118-151).

### TM-ORCH-23 — IDOR (PM sees only assigned customers)

**Verified.** `viewOrchestrationData` is not granted to customerProjectManager
(identity-stack.ts:319-326 — the grant names only orderOperations +
integrationEngineer), so a PM from the shared Cognito pool cannot read any
orchestration plan/item/projection/fallout data; customer-scoped status is
served from project-management projections (row-filtered by assignment,
`add-vertical-slice-ui`). Test:
`test_a_customer_pm_is_forbidden_on_every_read_with_no_data`
(test_orchestration_security.py:293).

## §4 Galaxy-specific checks (AGENTS.md §8.6)

| Check | Result |
|---|---|
| Command-queue producer trust | **Yes** — orchestration-stack.ts:481-503 (per-queue: EventBridge-only SendMessage + SourceAccount + TLS + explicit non-TLS Deny) |
| Callback endpoint authentication | **Yes** — no public callback endpoint; hub-owned HMAC for system callbacks; control callbacks internal Lambda IAM, grant scoped to the plan-item function's version/path (`:<name>:*` — re-verified after d560630e, TM-ORCH-03 row) |
| Cedar `orchestrationCommand` + `viewOrchestrationData` | **Yes** — all 14 operations gated, fail closed (policy.py:219-226); rejected commands publish nothing (events written only inside committed transactions, events.py:286-292) |
| Idempotency-key scoping | **Yes** — shared principal-scoped gateway (five verbs granted, orchestration-stack.ts:357-368); natural keys throughout |
| Amendment/cancellation races vs PONR | **Yes** — execution re-validates on receipt (TM-ORCH-05 above) |
| Prompt-injection surface | **N/A this change** — carry forward to the agent change |
| Secrets in step results / logs / events | **Yes** — all four redaction paths verified (TM-ORCH-11 above); git grep clean |
| SSRF | **Yes** — hub guard only; fixed targets, no request-derived URLs |
| Event payload spoofing | **Yes** — publisher binding + triggers-not-data + dedupe + envelope validation |
| Mass assignment in TMF PATCH | **N/A/Yes** — no PATCH; closed schemas |
| DLQ replay safety | **Yes** — dedupe + state guards + OCC + idempotent names/keys |

## Findings

### SEC-R2-01 (major) — router/coordinator control-callback grants on the bare plan-item ARN (board m-1288, owner devops-engineer) — **RESOLVED**

**Finding (re-verification 1):** `infra/lib/orchestration-stack.ts` router +
coordinator granted `lambda:SendDurableExecutionCallbackSuccess/Failure` on
the **bare** plan-item function ARN; control callbacks target the
version-qualified durable-execution resource, so delivery would AccessDenied →
absorbed (commands.py:215-223) → amend/cancel/retry/skip silently not
delivered. Fail-closed, but the control path was functionally broken.

**Resolution (commit 85158f06) — verified:** both grants now carry
`arn:aws:lambda:<region>:<account>:function:galaxy-dev-orchestration-plan-item:*`
— the fixed `ORCHESTRATION_PLAN_ITEM_FUNCTION_NAME` (imported from
integration-hub-stack.ts, orchestration-stack.ts:16) with a version/path
wildcard only; actions remain exactly the two callback actions, **no**
`lambda:InvokeFunction` (router: orchestration-stack.ts:414-422; coordinator:
orchestration-stack.ts:584-592). **Proof:** the deploy smoke's new LEG6 leg
(deploy-report.md §"Control-callback leg (LEG6)") — a `cancel` control callback
on a pre-PONR wait-for-operator item delivered on the version-qualified
resource (`control_callback_delivered: true`), the execution ran the saga and
finalized the item `cancelled`; the first smoke to exercise the control-
callback path end to end. Thread m-1288 verified + closed by the raiser.

No other findings. No minor findings requiring a board thread.

### OBS-2 (non-blocking observation, no board thread)

`_wait_for_operator` returns `{"status": "noop"}` on an invalid control command
(item_execution.py:917-922) instead of re-entering the wait with a fresh
callback id as the pinned rule table's wording says for the wait-for-completion
phase (item_execution.py:544-559 does re-enter). This is **safe** — no state
change, no saga past PONR, the item stays in `fallout` — and the functional
path is covered: `apply_fallout_action` delivers a later valid action via a
control callback when the execution is still waiting, or via a coordinator
re-invoke with a fresh execution name when it has ended
(commands.py:750-761). The deviation is wording-level only; no fix required.

### Red-flag (out of scope, posted to factory): corrupted board message files

Twelve board message files carry unresolved git merge-conflict markers and
are invalid JSON (`.opencode/board/messages/m-0396.json`, `m-0910.json`,
`m-0974.json` … `m-0983.json` — all from earlier changes). The board CLI
tolerates them today (`threads --open` / `list` still work), but the board UI
and any strict reader will choke, and they are the dialogue record for those
threads. Posted as a red-flag to factory (board hygiene); not a finding
against this change's code.

## Threat-model mitigations verified

All rows of `factory/threat-model.md` §3 (TM-ORCH-01…23) and §4 verified
against the delivered code as tabulated above — **yes** for every row except
the two marked N/A (TM-ORCH-12, TM-ORCH-20 — no agents in this change, with
carry-forwards recorded). TM-ORCH-03 re-verified after d560630e (scoped
wildcard, four criteria — see its row). TM-ORCH-04 fully verified: the
validation logic (rule table) and the delivery mechanism (router/coordinator
grants, scoped by 85158f06 after SEC-R2-01/m-1288, proven by the smoke's LEG6
leg) both hold.