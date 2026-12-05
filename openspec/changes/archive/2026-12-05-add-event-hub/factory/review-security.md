# Security review: add-event-hub (implementation)

Mode: `code` (post-test). Inputs: the threat model
(`factory/threat-model.md`, TM-01…TM-08), the changed files
(`services/event-hub/**`, `infra/lib/event-hub-stack.ts`,
`infra/test/event-hub-stack.test.ts`, `packages/py-common/src/galaxy_common/secrets.py`),
AGENTS.md §7/§8.6. Tests verified passing at review time:
`services/event-hub` pytest **126 passed**; `infra` jest event-hub suite
**18 passed** (incl. the TM-02 build-verification block); `npx cdk synth
Galaxy-dev-EventHub` exits **0** (cdk-nag clean, no unacknowledged findings);
`npm audit --omit=dev` **0 vulnerabilities**; event-hub adds no new Python
dependencies (only the workspace `galaxy-common`).

## Verdict

**PASS (minor-only).** All eight threat-model closures are implemented in the
built code/infra except one component of TM-06 (the CloudWatch alarm — see
RS-01). Three minor findings; no blocker or major. The core controls —
caller↔component publish binding (D10), zero public surface for the three
internal Lambdas, the boundary secrets guard (unweakened by the m-0030 fix),
the stage throttle, the size bounds + 400 mapping, the sweeper quarantine,
fail-closed Cedar, injection-free rule patterns, the SSRF-free callback model,
five-verb idempotency IAM, and correlation propagation — are all verified in
code, not just designed.

## Threat-model closure verification

| TM | Closure | Implemented? | Evidence |
|---|---|---|---|
| TM-01 | Caller↔component binding (D10) | **Yes** | `publish.py:271-302` — ordering parse → extract → `authorize(action="publishEvent", resource="EventEnvelope", extra_context={"sourceComponent": …})` → validate → `PutEvents`; absent/invalid source raises `TmfApiError(AUTHORIZATION)` (403) **before** any policy call that could not allow (`publish.py:284-288`). Stack Cedar policy `DemoPublishBinding` pins `Client::<m2mClientId>` to `context.sourceComponent == "demo"` (`event-hub-stack.ts:149-163`); the blanket `permit(principal is Client, …)` grant is **absent**. Unit tests `test_unbound_client_gets_403_and_no_put_events`, `test_absent_source_fails_closed_with_403`, `test_malformed_source_fails_closed_with_403`; real-AWS check `test_unbound_source_publish_is_forbidden_403` (test-report §7.3 item 8). |
| TM-02 | No public endpoints for internal Lambdas | **Yes** | `event-hub-stack.ts` creates no `FunctionUrl`/`Url` for sweeper/demo-publisher/demo-consumer; the only API Gateway integration targets the router. Build-verification test exists and passes: `infra/test/event-hub-stack.test.ts:243-286` — zero `AWS::Lambda::Url` resources, no integration references any of the three internal handlers, exactly one integration targeting `event_hub.router.handler`. |
| TM-03 | Boundary secrets guard (rule 6) | **Yes** | `publish.py:196-210` — `assert_no_secrets(envelope, context="event envelope", skip_bare_token_for=envelope_identifier_values(envelope))` runs before `PutEvents`; rejection is the fixed message "secret-shaped value detected in event envelope", never echoing the value (`SecretLeakError` carries only the context). **m-0030 fix does not weaken the guard:** `secrets.py:assert_no_secrets` skips the bare-40-char pattern **only for the exact controlled-identifier values** (type/source/subject/data.eventType); every other pattern (AKIA ids, Bearer tokens, key=value secret shapes) applies to every string in the payload. Regression test proves a real 40-char base64 secret embedded in `data` is still rejected while the 40-char TMF event name passes (`test_publish.py:296-305`). |
| TM-04 | Stage throttle 100/50 | **Yes** | `event-hub-stack.ts:260-265` — `GalaxyHttpApi` constructed with `throttle: { rateLimit: 100, burstLimit: 50 }`; the construct applies it as API Gateway v2 stage throttle settings (`galaxy-http-api.ts:85-98`). |
| TM-05 | Size bounds + 400 mapping | **Yes** | `publish.py:77-80,136-155` — body ≤250 KB, subject ≤512; `provisioning.py:63-66,131-172` — query ≤2048, value ≤256, unknown/duplicate/empty keys → 400 `InvalidQuery`. `publish.py:91-93,243-253` — `InvalidParameterException`/`ValidationException` from `PutEvents` map to 400 `InvalidEnvelope`; other codes propagate to the delivered 503 mapping; failed entries → 503. |
| TM-06 | Sweeper quarantine + alarm | **Partial** | Quarantine **implemented**: `event_sweep_state` table (migrations `0006`/`0007`), `sweeper.py:57,123-132` — attempts tracked, quarantine after 5, eligibility `NOT EXISTS` exclusion (`sweeper.py:61-67`) closes the LIMIT-100 starvation, success clears the state (`sweeper.py:199-201`), `PublishFailures` metric emitted (`sweeper.py:163`), `last_error` truncated to 500 chars and never carries the payload. **The CloudWatch alarm is NOT implemented** — see finding RS-01. |
| TM-07 | Dedupe TTL/scope limitations recorded | **Yes** (documentation) | `design.md:633-638` — "Dedupe limitations (threat-model TM-07, recorded acceptance)": 7-day TTL vs 14-day DLQ retention with the operational rule "redrive within 7 days", and the shared-table/no-per-key-IAM acceptance. Consumer claim TTL matches (`demo/consumer.py:57`). |
| TM-08 | Audit-coverage limitations recorded | **Yes** (documentation) | `design.md:1053,1071` — "Audit coverage and limitations (threat-model TM-08, recorded acceptance)": append-only-by-convention audit and log-only publish justified by the D10 binding. Redrive audit write implemented (`dead_letters.py:236-253`, operator subject + correlation id). |

## AGENTS.md §8.6 checks

- **Authentication on every route:** the router (`router.py:40-44`) dispatches
  `hub`/`publish`/`deadLetter` to three `tmf_handler`s, each with
  `auth=config.auth_config()` (RS256/JWKS, issuer + both client ids as
  audience); `tmf_handler` is required-by-default (construction fails without
  an explicit auth decision — `handler.py:190-196`). The router's 404 answers
  a route that addresses no protected data. The three internal Lambdas have no
  HTTP surface (TM-02). ✅
- **Authorization fail-closed:** `galaxy_common.policy.authorize` returns only
  on explicit ALLOW; deny → 403, no decision → 503 (`policy.py:219-233`);
  operator policy requires `principal is User && roles.contains("eventOperator")`;
  publish permits the bound M2M client only. ✅
- **Query/rule-pattern injection:** `derive_rule_pattern`
  (`provisioning.py:177-215`) builds the EventBridge pattern as a **JSON
  structure from validated values** (`json.dumps` at `create_rule`), never
  string-concatenated; keys fixed-order for deterministic merge. `consumerId`
  is regex-pinned (`^sqs:([a-z][a-z0-9-]{1,39})$`) before queue-name
  interpolation; all SQL parameterized (`%s`); sweeper table names
  regex-validated (`sweeper.py:54,102-120`). No `eval`/`exec`; no templating
  reachable from untrusted input. ✅
- **SSRF:** no outbound HTTP fetch to caller-supplied URLs anywhere in the
  change. Callbacks are pinned to `sqs:<consumerId>`; `https:` rejected 400
  (`provisioning.py:104-119`). The only `urlopen` (demo publisher's M2M token
  exchange, `demo/m2m.py:76-87`) targets the CDK-set Cognito token endpoint
  (env var, not user input) and never echoes the secret-bearing request. ✅
- **Input validation on every route:** Pydantic `HubCreate` (only `callback` +
  optional `query` — server fields not settable, T-16); envelope rules 0–6;
  paging/enum params validated (`tmf_helpers`); dead-letter `MessageId` used
  only for string comparison, never interpolated into SQL or names. ✅
- **Least-privilege IAM:** hub API role — DSQL connect, VP `IsAuthorized`
  scoped to the one store, `events:PutEvents` scoped to the bus, rule/queue
  grants scoped to the `galaxy-eventhub-*` namespace (wildcard = the namespace,
  acknowledged); **all five idempotency verbs granted**
  (`event-hub-stack.ts:308-319`, the m-0015 lesson — confirmed in-thread,
  board reply m-0038). Sweeper role: DSQL + PutEvents only. Demo consumer:
  Get/Put/DeleteItem on the two demo tables. Demo publisher: DSQL +
  `GetSecretValue` confined to the galaxy secret path. ✅
- **cdk-nag:** `npx cdk synth Galaxy-dev-EventHub` exits 0; every suppression
  is an explicit `Validations.acknowledge` with a written reason
  (`event-hub-stack.ts:588-688`). ✅
- **Secrets:** repo scan clean (only secret *names/paths* in code; the secret
  value is read from Secrets Manager at run time, `demo/m2m.py:64-67`, never
  logged/cached/returned — token cache holds only the access token);
  `tests/security/test_secret_inspection.py` covers repo/migration/CFN-output
  levels; sweeper `last_error` never carries payload or secret; no secrets in
  step results (no durable executions in this change). ✅
- **Correlation:** router 404 carries `x-correlation-id`; `tmf_handler`
  stamps every record; sweeper generates its own per run; demo consumer
  propagates `detail.correlationid`/`orderid`. ✅
- **Frontend:** N/A — no UI in this change.

## Findings

| Id | Severity | Owner | file:line | Finding |
|---|---|---|---|---|
| RS-01 | minor | devops-engineer | `infra/lib/event-hub-stack.ts` (no Alarm resource anywhere in `infra/`) | **TM-06 partially implemented: the CloudWatch alarm on `PublishFailures` is missing.** The threat-model TM-06 closure requires "a CloudWatch alarm on `PublishFailures` (threshold ≥1 over 5 min)". The sweeper emits the metric (`sweeper.py:163`) and the quarantine (the security-critical half) is implemented, but no `cloudwatch.Alarm` exists in the stack — persistent publish failures would be silent. Fix: add an alarm on the sweeper function's `PublishFailures` metric (Sum ≥ 1 over 5 min, `treatMissingData: "notBreaching"`), or record the deviation in the design/deploy report. Related: TM-06. |
| RS-02 | minor | backend-developer | `services/event-hub/src/event_hub/sweeper.py:152-154` | The `json.loads(payload)` for string payloads sits **outside** the per-row `try` (which only wraps `publish_envelope`), so a malformed row would abort the entire sweep of that table — contradicting the module docstring's "the sweeper contains every publish failure" and re-opening a (narrower) starvation path. Today `payload` is DSQL `jsonb` (returned as a dict), so this is a defensive path only. Fix: move the parse inside the per-row `try` so a malformed row is recorded as a failure and quarantined like any other. Related: TM-06. |
| RS-03 | minor | backend-developer | `services/event-hub/src/event_hub/sweeper.py:13-14,155-158` | The sweeper republishes via `publish_envelope` **without re-running `validate_envelope`** (rules 1–6, incl. the rule-6 secrets guard), while the docstring and the threat model describe the shared path as "validation + PutEvents". Not exploitable — outbox rows are guarded at write time by `OutboxWriter.write` and the sweeper has no HTTP surface — but the stated guarantee is stronger than the code. Fix (defense-in-depth, cheap): call `validate_envelope(payload)` before `publish_envelope` on the sweeper path, or correct the docstring/threat-model wording. Related: TM-03. |

## Threat-model mitigations verified (summary)

- TM-01 caller↔component binding: **yes** (code + Cedar policy + real-AWS check).
- TM-02 no public endpoints: **yes** (stack + passing build-verification test).
- TM-03 boundary secrets guard: **yes** (unweakened by m-0030; regression test).
- TM-04 throttle 100/50: **yes** (explicit stage settings).
- TM-05 size bounds + 400 mapping: **yes**.
- TM-06 quarantine: **yes**; alarm: **no** (RS-01).
- TM-07 / TM-08 recorded limitations: **yes** (design.md, documentation only).
- Fail-closed Cedar, injection-free patterns, SSRF-free callbacks, five-verb
  idempotency IAM, nag-clean synth, secret hygiene, correlation propagation:
  **yes** (see §8.6 checks above).

```handoff
status: PASS
change: add-event-hub
stage: review-security
agent: security-reviewer
summary: Implementation review complete — all 8 threat-model closures verified in the built code/infra (126 pytest + 18 jest passing, cdk synth nag-clean, npm audit 0 vulnerabilities), except one TM-06 component: the CloudWatch alarm on PublishFailures is missing (quarantine itself is implemented). Three minor findings (missing alarm; sweeper parse outside the per-row try; sweeper path skips re-validation vs its docstring) — no blocker or major, so PASS with minors listed. Board red-flag m-0015 answered in-thread (m-0038): the stack grants all five idempotency verbs.
artifacts:
  - openspec/changes/add-event-hub/factory/review-security.md
issues:
  - id: review-security-1
    severity: minor
    owner: devops-engineer
    detail: TM-06 alarm missing — no cloudwatch.Alarm on the sweeper PublishFailures metric anywhere in infra/ (threat-model TM-06 closure requires threshold >=1 over 5 min); add the alarm or record the deviation.
  - id: review-security-2
    severity: minor
    owner: backend-developer
    detail: sweeper.py:152-154 — json.loads of a string payload is outside the per-row try; a malformed row aborts the whole table sweep; move the parse inside the try so it quarantines like other failures.
  - id: review-security-3
    severity: minor
    owner: backend-developer
    detail: sweeper.py republishes via publish_envelope without re-running validate_envelope (rules 1-6 incl. the secrets guard) while docstring/threat model claim "validation + PutEvents"; add the re-validation or correct the wording (not exploitable — publisher-side guard at write time, no HTTP surface).
questions:
next: factory
```