# Security review: add-notification-service (code stage)

- **Stage:** review-security · **Reviewer:** security-reviewer · **Date:** 2026-12-16
- **Mode:** code — reviewed the delivered implementation (`services/notifications` @ `430dedf2` + `5e145c21`, `simulators/email-capture`) against `factory/threat-model.md` (cycles 0–1) and AGENTS.md §8.6.
- **Inputs:** proposal.md, specs/notifications/spec.md, design.md (incl. the TM-6 AppSync correction), factory/threat-model.md, factory/test-report.md (PASS, re-test `4cb8fc9e`), contracts/openapi/notifications.yaml, contracts/openapi/simulators/email-capture.yaml, board m-1877 (test-engineer review-request), m-1584/m-1585/m-1628 (design-record corrections — verified and closed in-thread).
- **Verdict: PASS** — no blocker, no major. Two minor observations recorded (no fix required; see §4).

## 1. Verdict rationale

Every threat-model mitigation required at build time (V-1…V-7, R9) is verified in the
delivered code, not just in tests. The two majors from the threat-model cycle (TM-1
unauthenticated capture surface, TM-2 dedup-marker-before-commit) are correctly fixed in
the delivered implementation. Cedar is fail-closed on both policy-gated surfaces. No
secrets in code, logs, events or responses. All findings from the threat model that were
marked "build must enforce" are enforced.

## 2. Focus-area verification (delivered code, per the handoff)

### V-1 / V-2 — owner-scoping (recipient = verified token subject only)

**Verified — structural, in the delivered code.**

- `notifications.py:_caller_subject()` (lines 188–194) is the ONLY source of the
  recipient on all four user endpoints (`list_notifications`, `unread_count`,
  `get_notification`, `mark_read`); it reads `current_caller().subject` and raises 401
  if absent. No header, query or body field feeds the recipient anywhere — the
  `GET /notification` query params are `unread`/`category`/`orderId`/paging/`fields`
  only; there is no recipient parameter on any user route (pinned by
  `test_list_has_no_recipient_parameter` + security `test_v1_list_ignores_filters_naming_another_user`).
- SQL carries the recipient in the WHERE clause, single statement (no select-then-check):
  - `repository.get_notification` — `where=("id = %s", "recipient_user_id = %s", "channel = 'in-app'")`;
  - `repository.mark_read` — one UPDATE with `recipient_user_id = %s` + `state = 'unread'` in the WHERE (rowcount-driven; a foreign id marks nothing → 404);
  - `repository.list_notifications` / `count_unread` / `get_email_sibling` — all keyed by `recipient_user_id = %s`.
  A foreign id returns None → 404 indistinguishable from missing, no content (I-8).
- All SQL is parameterized (`%s`-bound via the validated `select_from`/`count_from`/
  `insert_into`/`update_from` helpers); the only identifier interpolation is
  `delete_older_than`'s table name, double-guarded (`safe_identifier` fullmatch +
  `RETENTION_TABLES` whitelist; `deadline_sweep_checkpoint` deliberately excluded — TM-3).

### V-3 — log hygiene

**Verified.** `tmf_handler` logs method + path only, never body/headers (galaxy_common
handler.py, the I-8 rule); unexpected exceptions are contained as a generic TMF 500
("Internal service error") with no internal detail. Grep over all
`services/notifications` log statements: no email body, recipient address or
notification content in any log line, metric or error message. `EmailTransportError`
carries only exception type + HTTP status + the simulator's own `reason` (≤200 chars,
attribute names — never content); `_safe_error_reason` (notify.py:453) never includes
the body. The consumer's permanent-reject log carries the event *type* (metadata), not
event content. Announced payloads are built field-by-field with no email field
(structural — `events.announced_notification`; pinned by
`test_v3_announced_payloads_carry_no_email_field`). Security suite:
`test_v3_failure_paths_leak_no_pii_or_content` + the announced-payload pin.

### V-7 — capture API key

**Verified.** `simulators/email-capture/router.py:_require_api_key` (lines 88–101):
`hmac.compare_digest(expected, supplied)` — constant time, never `==`; missing/wrong
key → 401 on **all three** capture ops (`_capture_core`, `_list_core`,
`_retrieve_core` each call it first). The key comes only from Secrets Manager
(`galaxy/dev/email-capture-simulator/api-key`, run-time read, 300 s in-memory warm-env
cache — same pattern as the M2M token cache); never logged, never echoed in responses,
never hard-coded (secret grep over both packages clean; pinned by
`test_v7_no_hardcoded_key_material_in_the_scanned_trees` +
`test_v7_capture_router_uses_constant_time_comparison` +
`test_v7_capture_key_never_echoed_in_responses_or_logs`). Consumer side:
`transport.CaptureTransport` reads the key from the `GALAXY_EMAIL_CAPTURE_API_KEY_SECRET`
reference per send; the URL is validated absolute-https at construction (SSRF: fixed
stack config, never rule/user-editable). Control API stays Cognito JWT + `admin` role
with Idempotency-Key on the commands. Contract carries the global `apiKeyAuth` scheme +
vendor-style 401 on all three capture ops (TM-1 fix delivered).

### Cedar fail-closed

**Verified.** `rules._authorize_rules()` / `ops._authorize_ops()` call
`galaxy_common.policy.authorize`, which raises 503 `PolicyServiceUnavailable` on policy
outage — never 403, never open (policy.py:315–340: a contained 500 keeps the request
denied). Non-admin rule write → 403 with nothing stored (pinned:
`test_cedar_non_admin_rule_write_403_no_data_no_rule_stored`,
`test_cedar_policy_outage_503_fail_closed_on_both_surfaces`). The four user endpoints
carry **no** policy call — recipient scoping is structural
(`test_cedar_user_endpoints_carry_no_policy_call`). The async command path makes the
**same** Cedar decision per message (commands.py — no internal-command shortcut; the
principal is rebuilt from the closed envelope and re-authorized inside the shared
handler; R1 trust invariant pinned in code + test).

### TM-6 — AppSync per-user subscription auth (m-1628 design correction)

**Verified — the design correction matches the delivered posture.** design.md:1293–1305
now pins: shared AppSync Events API key is **publish-side (Lambda) only**, never in a
frontend; every browser subscription to `/users/{userId}/notifications` must pass
per-user auth (Cognito JWT via the AppSync Events Lambda authorizer, `sub` == path
`userId`, reusing the project-management authorizer pattern, m-1691). The delivered
code matches: `announce.py` is publish-side only (key from Secrets Manager, never
logged, fail-open D7 no-op when the config pair is absent); there is no subscription
code and no AppSync deployment in this change. The requirement is a hard precondition
for the owning UI change (carry-forward #3; factory decision m-1630 honoured).

### TM-2 dedup path (post-commit ordering) — no TOCTOU leak

**Verified.** `consumer._process_record`: step 2 **reads** the marker
(`dedup.marker_exists`; a read failure fails open toward processing — a dedup-table
outage never silently drops); steps 3–6 process and commit; step 7
(`dedup.write_marker_best_effort`) writes the marker **after** the DSQL commit
succeeds, best-effort (failure logged + metric'd, never fails the message). Crash
windows all land safe: crash before commit → marker absent → redelivery reprocesses;
concurrent duplicate deliveries → both process → the DSQL unique key
`(source_event_id, recipient_user_id, channel)` dedups (skip-row, never retry). The
unique key includes `recipient_user_id`, so no reordering can leak a cross-user
notification. Pinned by `test_tm2_pre_commit_crash_marker_absent_redelivery_reprocesses`
+ `test_tm2_marker_write_failure_never_fails_the_message`. TM-7 component-prefix check
delivered (`_QUEUE_LEGS` map; mismatch → permanent reject; unknown queue → permanent
reject; canary → silent ack).

### R9 — scoped MCP tool mapping

**Verified at code level; gateway allowlist is a recorded carry-forward.** The single
tool maps to `GET /notification`, whose recipient is the token subject by construction —
an agent caller cannot read another user's notifications even if a filter names one
(pinned: `test_r9_tool_mapping_returns_only_caller_rows_no_state_change`). Defense in
depth: even if the AgentCore Gateway target were mis-registered to expose rule/ops
operations, those carry `manageNotificationRules`/`operateNotifications` Cedar gates —
a user-token agent caller gets 403. The exact-one-operation allowlist (V-4) + the five
eval cases land with roadmap #8/#13 (test-report carry-forward #1/#2; `agents/` does not
exist yet). Acceptable.

### AGENTS.md §8.6 checklist

| Check | Verdict | Evidence |
|---|---|---|
| Every API authenticated | **Yes** | notifications.yaml global `cognitoBearer`; every route through `tmf_handler(auth=...)`; email-capture capture ops API-key authenticated (TM-1 fix — the §8.6 exception is resolved), control ops Cognito + admin. |
| Callback endpoints verify signatures | N/A | No callbacks/webhook receivers in this component (threat-model §2). |
| Authorization via Verified Permissions; PM scoping | **Yes** | Cedar fail-closed on both gated surfaces; user surface owner-scoped by construction (no customer surface here — internal users only). |
| SSRF guard on outbound | **Yes by construction** | All outbound destinations are fixed env config (hub publish URL, three upstream API URLs, capture URL validated absolute-https at startup, AppSync endpoint from config). No rule-, user- or event-derived URL anywhere. Path params quoted (`quote(safe='')`) in the resolution chains. |
| Input validation at every boundary | **Yes** | Closed Pydantic models (`extra="forbid"`) on create/patch/envelope; UUID-validated path ids; paging/`fields=`/filter allow-lists; template-token validation at rule-write; closed capture payload. |
| Mass assignment (TMF PATCH) | **Yes** | `NotificationRuleUpdate` is closed; `name`/`category`/`triggerKind` absent → 400 (replace-don't-morph). |
| Secrets only in Secrets Manager | **Yes** | M2M secret, capture API key, AppSync key — all Secrets Manager references; no secret value in code, env values, logs, events, outbox payloads or responses (grep clean + V-7 pins). |
| DLQ replay safety (idempotency) | **Yes** | Two-layer dedup (post-commit marker + authoritative unique key); Idempotency-Key gateway on create/patch/resend/sweep; mark-read idempotent-by-state; checkpoints atomic with notifications (ADR-0027). |
| `cdk-nag` clean; IAM least privilege | **Pending (infra leg)** | `infra/lib/notifications-stack.ts` does not exist yet — group 8 devops infra is held (test-report: deploy-gated until the retired-versions deploy). Code-level posture is consistent with the design's role table (no `DbConnectAdmin` in any runtime code path; the API role's only `lambda:InvokeFunction` target is the sweep function per `config.sweep_function_name()`). **The infra legs (V-5: cdk-nag, role grants, the queue-policy R1 invariant, the capture-key secret provisioning) must be re-verified at the deploy stage** — carried, not waived. |
| Dependency audits | **Yes** | pip-audit clean (test-report); npm audit findings are all in the pinned OpenSpec CLI toolchain, pre-existing, untouched by this change. |

## 3. Threat-model mitigations verified

| Item | Verified in delivered code? |
|---|---|
| TM-1 capture surface API-key auth (constant-time, Secrets-Manager-only) | **Yes** — router.py:88–101, all three capture ops; contract global `apiKeyAuth` |
| TM-2 post-commit dedup marker ordering | **Yes** — consumer.py steps 2/7, dedup.py |
| TM-3 checkpoints exempt from age retention | **Yes** — `RETENTION_TABLES` excludes the checkpoint table; `retire_checkpoints` is the only exit |
| TM-4 rule-write audit (names-only, fail-open + alarm) | **Yes** — rules.py `_audit_rule_write` (field names, never values) |
| TM-5 plain-text email + CR/LF strip at the transport boundary | **Yes** — transport.py `strip_crlf` on subject/to/from for both transports; `Body.Text` only |
| TM-6 AppSync subscription-side per-user auth pinned | **Yes** — design.md:1293–1305 matches delivered publish-side-only posture (UI-change precondition) |
| TM-7 component-prefix check + DbConnect (not Admin) in runtime code | **Yes** — consumer.py `_QUEUE_LEGS`; no admin DB usage in code (infra leg pending) |
| V-1/V-2 owner-scoping + single-statement recipient WHERE | **Yes** — notifications.py + repository.py |
| V-3 log hygiene / 500 bodies | **Yes** — tmf_handler containment + grep clean |
| V-4 gateway allowlist (one operation) | **Carry-forward** — roadmap #8/#13; code-level scoping safe regardless (Cedar gates the other surfaces) |
| V-5 cdk-nag + IAM grants | **Pending** — infra not built (group 8); re-verify at deploy |
| V-6 closed-payload strictness + 404 indistinguishability | **Yes** — closed models + contract pins (37/37) |
| V-7 capture key handling | **Yes** — see §2 |
| R9 tool scoping | **Yes** (code level); evals carry to #13 |

## 4. Observations (minor — no fix required, no board thread raised)

1. **`ops.py:251/327` use bare `assert`** for two invariants that "cannot happen"
   (email row always carries an address; reloaded delivery always exists). Under
   `python -O` asserts are stripped and the resend would send to the string `"None"`.
   Lambda does not run with `-O`, so there is no reachable path; noted for the
   code-reviewer's quality pass, not a security defect.
2. **`notifications.py:_request_correlation_id` falls back to the raw
   `x-correlation-id` header** when no correlation context exists (m-0139 posture:
   never echo a malformed raw value). In the delivered wiring the tmf_handler always
   establishes a resolved correlation first, so the fallback is dead code; if it ever
   became reachable, an attacker-controlled correlation id could ride the state-change
   outbox payload. No action — recorded so a future refactor does not make it live.

## 5. Board record

- **m-1877** (test-engineer review-request, addressed to code-reviewer +
  security-reviewer): answered in-thread — security review of the test artifacts and
  the TEST-N1/N2/N3 dispositions complete; the security suite (19 tests) covers
  V-1/V-2/V-3/V-7, R9, Cedar fail-closed, TM-2 and TM-7 as claimed; the dev-suite
  skip posture (m-1876 → seed-time fixture users, m-1903) is acceptable for the deploy
  stage. Raiser (test-engineer) closes.
- **m-1584** (SEC-TM-1 fullmatch): verified — `packages/py-common/.../db.py:296`
  carries the `$`-free pattern used with `.fullmatch()` (line 319), and
  `refactor-shared-outbox-sweeper/design.md` pins fullmatch in D-H4/§B/§C.2 incl. the
  trailing-newline rejection case. Verified + closed as raiser.
- **m-1585** (SEC-TM-2 residual note + dynamic-`.join` refinement): verified —
  design.md §F carries the accepted-residual paragraph (line 1468) and the
  dynamic-operand `.join` flagged-node kind (line 1448), residual narrowed to shapes
  (1) and (3). Verified + closed as raiser.
- **m-1628** (TM-6 AppSync red-flag): verified — the design correction (m-1910,
  design.md:1293–1305) pins the per-user subscription-auth requirement exactly as the
  red-flag demanded, and the delivered code matches (publish-side only, no
  subscription surface). The UI-change precondition stays tracked (factory decision
  m-1630; test-report carry-forward #3). Verified + closed as raiser.
- No new findings requiring a board thread (the two observations above need no fix).

## 6. Verdict

**PASS.** No blocker or major finding. The delivered implementation enforces every
build-time mitigation the threat model required; the two minors are observations with
no action. The infra legs (V-5 cdk-nag/IAM, the R1 queue policy, the capture-key
secret provisioning, the real-Cedar leg, the 13 deploy-gated dev legs) are **pending
group-8 infra** and must be re-verified at the deploy stage — recorded as a carry, not
a waiver.

```handoff
status: PASS
change: add-notification-service
stage: review-security
agent: security-reviewer
summary: Security review of the delivered notification-service + email-capture implementation: PASS. All threat-model build verifications (V-1/V-2 owner-scoping, V-3 log hygiene, V-7 capture-key handling, Cedar fail-closed, TM-2 post-commit dedup ordering, TM-6 AppSync posture, R9 tool scoping) are verified in the delivered code, not just tests. No blocker or major finding; two minor observations recorded (ops.py asserts; a dead-code correlation-id fallback) with no fix required. The three design-record correction threads (m-1584, m-1585, m-1628) are verified and closed in-thread; m-1877 answered. Infra legs (cdk-nag, IAM grants, real-Cedar, deploy-gated dev legs) are pending group-8 infra and carried to the deploy stage.
artifacts:
  - openspec/changes/add-notification-service/factory/review-security.md
issues: []
next: factory
```