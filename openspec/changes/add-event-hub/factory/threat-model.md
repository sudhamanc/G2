# Threat model: add-event-hub

Mode: `threat-model` (post-LLD; **rework verification pass** — all 8 findings re-checked
against the reworked design.md D1–D10 and the updated contracts; every finding verified
closed, see §5). Inputs: `proposal.md`, `design.md` (HLD + LLD, D1–D10),
`specs/event-hub/spec.md`, `contracts/openapi/event-hub.yaml`,
`contracts/asyncapi/event-hub.yaml`, AGENTS.md §2.4/§7/§8.6 (binding). Reference pattern:
the delivered identity-access threat model (archive `2026-12-04-add-identity-access`);
its TM-01…TM-08 closures (RS256 pinning, `token_use`, deterministic principal-kind rule,
required-by-default auth, principal-scoped idempotency) are inherited by the hub because
the hub reuses `galaxy_common.auth` / `tmf_handler` / the idempotency helper as-is.

## 1. Assets and data classification

| Asset | Classification | Where it lives | Notes |
|---|---|---|---|
| Event payloads (`data.event` bodies) | Order/customer-adjacent business data; **no PII, no secrets by rule** | Envelope → bus → per-consumer queues → DLQs | Guarded publisher-side by `assert_no_secrets` (py-common) **and re-checked at the hub boundary** (validation rule 6, design D10-era rework; TM-03 closed) |
| M2M client secret | Secret | Secrets Manager only (`galaxy/dev/identity/m2m-client-secret`, delivered) | Read by demo publisher via `GetSecretValue`; no new secrets in this change |
| Access/refresh tokens | Bearer credentials | Client-side; short-lived (60 min) | Inherited from identity-access; no revocation until expiry |
| Hub registrations (`event_subscription`) | Integrity-critical routing data | DSQL | `query` determines what a consumer receives; tampering = event redirection/suppression |
| Redrive audit (`event_redrive_audit`) | Security evidence | DSQL (append-only by convention) | Operator identity, time, message id, outcome |
| Dedupe state (`galaxy-event-dedupe`) | Integrity-critical (consumer-side) | DynamoDB, TTL 7 d | A cleared/spoofed claim enables double effects or suppresses events |
| Outbox rows | Publisher-owned operational data | DSQL, component-prefixed tables (D9) | Sweeper reads them; table names regex-validated before interpolation |
| Delivery queues / DLQs / bus rules | AWS delivery infrastructure | SQS / EventBridge, provisioned at registration time | Runtime AWS mutation on a user command — the hub's IAM role is a high-value target |
| Cedar policies + `eventOperator` role | Security configuration | Existing Verified Permissions store; Cognito group | Default-deny; additive |
| Platform idempotency records | Operational | DynamoDB (delivered table) | Principal-scoped effective keys (ICA TM-01 binding inherited) |

No durable executions in this change, so "secrets in step results" is N/A; secrets in
logs are covered by Powertools redaction + `assert_no_secrets` (publisher-side).

## 2. Trust boundaries and entry points

| Boundary / entry point | Exposure | Controls |
|---|---|---|
| Publisher (component / demo) → `POST /publish` | M2M client-credentials JWT | Handler-side RS256/JWKS auth + fail-closed Cedar `publishEvent` with **caller↔component binding** (D10: `extra_context={"sourceComponent": …}`, per-client policy, unbound source → 403 fail-closed); envelope validation rules 0–6 incl. boundary secrets guard; natural-key idempotency (envelope `id`) |
| Operator (user JWT) → `/hub`, `/hub/{id}`, `/deadLetter*` | Public HTTP API | Handler-side JWT + Cedar (`eventOperator`/admin); `Idempotency-Key` required on register and redrive; TMF-shaped 401/403/503 |
| Hub Lambda → AWS provisioning (`CreateQueue`/`SetQueueAttributes`/`CreateRule`/`DisableRule`/`DeleteQueue`) | AWS-internal | Least-privilege IAM scoped to `galaxy-eventhub-*` queue/rule namespace; ownership tag decides deletion; idempotent provisioning with compensation |
| Bus → consumer queues | AWS-internal | Queue policies restricted to the rule's target role and the consumer's ESM role; no public queue URLs (build-verify, cdk-nag) |
| EventBridge Scheduler → sweeper Lambda | AWS-internal | Own IAM role, no HTTP trigger; **must have no function URL** (build-verify, TM-02) |
| Demo publisher / consumer | Internal Lambdas | **IAM-authenticated invocation only** — `aws lambda invoke` (demo script), SQS ESM (consumer); **no function URL, no HTTP route** for any of the three internal Lambdas (build-verification item; TM-02 closed) |
| Handler → Verified Permissions | AWS-internal | Fail closed: timeout/error → 503, never allow (inherited from ICA) |

Not applicable to this change: outbound HTTP to caller-supplied URLs (no SSRF surface —
callbacks pinned to `sqs:<consumerId>`, `https:` rejected with 400); callback/webhook
endpoints (none); agents/MCP tools and prompt injection (none); TMF PATCH (deliberately
absent — registration is immutable, replace = unregister + register).

## 3. STRIDE table

| # | Threat | Element | S/T/R/I/D/E | Likelihood / Impact | Required mitigation | Design covers? |
|---|---|---|---|---|---|---|
| T-1 | Forged/tampered token accepted | `galaxy_common.auth` (reused) | S | Low / High | RS256 pinning, `iss`, `exp`/`nbf`/`iat`, `token_use`, audience — all closed in ICA TM-01 and inherited as-is | Yes (delivered helper) |
| T-2 | User token used on machine endpoint, or M2M token on operator endpoints | Cedar policies | E | Low / Medium | `registerHub` etc. require `principal is User` + `eventOperator`; `publishEvent` permits `Client` only — cross-kind calls denied by default-deny | Yes (D8 policy text; ICA-08 pattern) |
| T-3 | **Any M2M client publishes events impersonating any component** (`source: urn:galaxy:<other>`) | `POST /publish` + Cedar | S | Low / High | Caller↔component binding: handler passes the claimed component into the Cedar context (`extra_context={"sourceComponent": …}`); each M2M client is bound to its component(s) via `context.sourceComponent` match; unbound/invalid source → 403 fail-closed; blanket Client grant deliberately rejected (D10) | **Yes** (D10; design › Security and IAM › Cedar; contract `POST /publish` description; 403 example in Error model; real-Cedar integration check mandated) |
| T-4 | Anonymous endpoint via forgotten auth wiring | `tmf_handler` wiring | E | Low / High | Required-by-default auth with construction-time failure (ICA TM-02 closure) — hub handlers all use `auth=AuthConfig(...)` | Yes (inherited) |
| T-5 | **Demo publisher exposed as unauthenticated HTTP** | demo-publisher trigger | E | Low / Medium | Trigger contradiction resolved: demo-publisher invoked via IAM-authenticated `aws lambda invoke` (operator-run demo script); **no function URL, no HTTP route** for demo-publisher, demo-consumer or event-hub-sweeper; build-verification item asserts zero `FunctionUrl`/`Url` + no API route for all three | Yes (design › Handlers; Test design hooks › Build-verification) — TM-02 closed |
| T-6 | Query-string injection into EventBridge rule patterns / DSQL | registration `query` | T | Low / Medium | Query grammar pinned (5 keys, single exact-match values, URL-encoded); pattern built as a JSON structure from validated values, never string-concatenated; DSQL parameterized; `consumerId` regex-pinned before queue-name interpolation; **value bounds added** (value ≤256, query ≤2048 → 400 `InvalidQuery`) | Yes (grammar + parameterized SQL + regex + bounds; TM-05 closed) |
| T-7 | Outbox table-name injection in sweeper | `GALAXY_OUTBOX_TABLES` | T | Low / High | Identifiers cannot be parameterized; names validated against `^[a-z_][a-z0-9_]*$` before interpolation; env var is CDK-maintained, never user input | Yes (D9) |
| T-8 | SSRF via registration `callback` | `POST /hub` | S/T | Low / High | Callback pinned to `sqs:<consumerId>`; `https:` rejected 400; no outbound HTTP fetch anywhere in this change; future HTTP callbacks land behind the integration-hub SSRF guard | Yes (HLD Security; contract) |
| T-9 | Registration floods AWS provisioning (queue/rule quota, cost) | register + IAM role | D/E | Low / Medium | Operator-only (Cedar); one-active-per-consumer (409); EventBridge rule quota bounded; **stage throttle 100 rps / 50 burst on the HTTP API** (design › Security and IAM) | Yes (TM-04 closed) |
| T-10 | Publish flood / oversized envelopes (cost, PutEvents 256 KB limit) | `POST /publish` | D | Low / Medium | M2M-only + stage throttle; **size bounds** (body ≤250 KB, subject ≤512, query value ≤256 / query ≤2048) → 400; **PutEvents parameter rejections mapped to 400** (throttle/timeout stay 503) | Yes (validation rule 0; Error model; contract examples; TM-04/TM-05 closed) |
| T-11 | Poison message redriven in a loop / redrive abuse | redrive API | D/E | Low / Low | Operator-only + audited; each redrive is an explicit authorized action; consumer receive counter restarts by design; idempotent via required `Idempotency-Key` (principal-scoped) | Yes (audit + idempotency) |
| T-12 | Cross-consumer redrive (message sent to the wrong consumer) | redrive matching | T | Low / Medium | Redrive returns the message to the **source queue of the DLQ where it was found**; `MessageId`s unique per message; first-match-wins documented | Yes |
| T-13 | Dedupe `eventId` spoofing / claim clearing (suppress or double-apply events) | `galaxy-event-dedupe` | T | Low / Medium | Keyed `(consumer, eventId)`; claims are conditional writes; limitations recorded: 7-day TTL vs 14-day DLQ retention → **operational rule: redrive within 7 days**; shared table, no per-key IAM scoping (accepted for showcase) | Yes (design › Data model › Dedupe limitations; TM-07 closed) |
| T-14 | Sweeper republish loop on permanently malformed rows | sweeper | D | Low / Low | **Quarantine after 5 failed attempts** via hub-owned `event_sweep_state` table (migration 0006) + CloudWatch alarm on `PublishFailures`; quarantined rows excluded by the eligibility `NOT EXISTS`, closing the LIMIT-100 starvation | Yes (design › Outbox sweeper › Quarantine + alarm / Starvation; TM-06 closed) |
| T-15 | Secrets riding an event | publish boundary | I | Low / High | `assert_no_secrets` runs publisher-side (py-common) **and is re-run at the hub boundary as validation rule 6** before `PutEvents` — 400 `InvalidEnvelope`, offending value never echoed; contract `PublishRejected` has a `secretDetected` example | Yes (design › Publish path rule 6; contract; TM-03 closed) |
| T-16 | Mass assignment in registration | `POST /hub` | T | Low / Medium | No PATCH (immutable registration); `HubCreate` accepts only `callback` (+ optional `query`); `consumerId` derived server-side from the callback; server fields (`state`, `createdAt`, queue names) not settable from input | Yes (contract) |
| T-17 | Unregister deletes the wrong queue / orphaned resources | provisioning retirement | D/T | Low / Medium | Deletion only for queues the hub created (`owner=event-hub` tag); pre-provisioned queues left to their owning stack; `DisableRule` before retire makes every failure mode retry-convergent; `OrphanQueue` metric on best-effort delete failure | Yes (ownership + ordering) |
| T-18 | In-flight messages discarded on unregister | queue retirement | D (data loss) | Low / Low | Explicit operator action; documented trade-off in design | Yes (recorded) |
| T-19 | Audit tampering / publish non-repudiation | `event_redrive_audit`, publish path | T/R | Low / Medium | Redrive audit append-only by convention (shared DSQL role can write — recorded, insert-only user is a later hardening item); publish is log-only — **acceptable under D10** because the caller's client id is bound to the claimed source component, so log attribution is to a credentialed client; both limitations recorded | Yes (design › Audit coverage and limitations; TM-08 closed) |
| T-20 | Dead-letter body read by unauthorized caller | `GET /deadLetter*` | I | Low / Medium | Operator-only (Cedar); bodies are order-adjacent data, operator-readable by design (cockpit surface); no per-consumer scoping in this change — record | Yes (with recorded scope) |
| T-21 | Policy-service outage converts to allow | `galaxy_common.policy` (reused) | R | Low / High | Fail closed: 503, never allow; spec scenario "Policy-service outage fails closed" | Yes (D4; inherited ICA closure) |
| T-22 | Real-IAM gaps invisible to moto tests | provisioning, redrive, sweeper | — | Medium / Medium | Board red-flag m-0015 lesson: design mandates ≥1 real-AWS integration check (register→provision→publish→unregister, sweeper recovery, full demo story) before "done" | Yes (Test design hooks) |

## 4. Galaxy-specific checks

- **SSRF via registry URLs / callback URLs:** N/A and pass — the `callback` is a logical
  SQS target (`sqs:<consumerId>` only); `https:` is rejected with 400; there is no
  outbound HTTP fetch to caller-supplied input anywhere in this change. The design
  correctly defers HTTP callbacks to a later change behind the integration-hub SSRF
  guard (registered hosts only; no private/link-local/metadata ranges).
- **Callback spoofing:** N/A — no HTTP callback endpoints and no HMAC/OAuth verification
  surface in this change. Delivery is intra-AWS (bus → queue), queue policies restricted
  to the rule target role and consumer ESM role; no public queue URLs (build-verify).
- **IDOR:** N/A — hub APIs are operator-scoped infrastructure surfaces; no customer- or
  PM-scoped data is exposed. `listHub`/`listDeadLetter` return all registrations/consumers
  to any operator role — recorded as intended (cockpit surface), not an IDOR.
- **Prompt injection / agent tool overreach:** N/A — no agents or MCP tools in this
  change. Forward note for the agents initiative: the dead-letter API returns raw event
  bodies; when an agent consumes it, those bodies are untrusted tool output and must be
  handled as such.
- **Secrets in step results, logs or events:** no durable steps in this change. Events:
  `assert_no_secrets` runs publisher-side **and is re-run at the hub boundary**
  (validation rule 6) before `PutEvents` — a direct `POST /publish` caller cannot
  bypass it; the rejection message never echoes the offending value (TM-03 closed). Logs: Powertools redaction inherited; build-verify that no
  envelope body or token is logged at the publish boundary.
- **Mass assignment in TMF PATCH:** N/A — PATCH is deliberately absent; registration is
  immutable (replace = unregister + register); input schema is minimal and
  server-owned fields are not settable from the request.
- **DLQ replay safety (idempotency):** covered — redrive requires `Idempotency-Key`
  (principal-scoped effective keys, ICA TM-01 binding), is audited (operator, time,
  message id, outcome), returns the message to its own consumer's source queue, and
  consumer-side dedupe on `eventId` makes replay effect-free within the 7-day TTL
  (post-TTL caveat recorded, TM-07). Sweeper double-publish is explicitly allowed and
  neutralized by consumer dedupe (spec scenario).

## 5. Findings

| Id | Severity | Status | Area | Verification (rework pass) |
|---|---|---|---|---|
| TM-01 | **major** | **RESOLVED** | publish authorization | Decision D10 (design › Detailed design) rejects the blanket Client grant: the publish handler passes the claimed component into the Cedar context (`extra_context={"sourceComponent": …}`), each M2M client is bound to its component(s) via `context.sourceComponent` match (policy text in Security and IAM › Cedar), unbound/invalid source → 403 fail-closed, and the demo publishes only as `urn:galaxy:demo`. Contract `POST /publish` documents the binding and the 403; Error model lists the unbound-source 403; a real-Cedar integration check (publish under an unbound source → 403) is mandated in Test design hooks. |
| TM-02 | **major** | **RESOLVED** | demo publisher invocation path | The handler table now states demo-publisher's trigger is **IAM-authenticated `aws lambda invoke`** (operator-run demo script) with **no function URL, no HTTP route**; demo-consumer (SQS ESM) and event-hub-sweeper (Scheduler) likewise have none. A dedicated "Internal Lambdas have no public surface" paragraph plus a **build-verification item** (stack test / deploy smoke asserts zero `FunctionUrl`/`Url` and no API route for all three) closes the contradiction. |
| TM-03 | minor | **RESOLVED** | hub-boundary secrets guard | Validation rule 6 runs `galaxy_common.secrets.assert_no_secrets(envelope)` on the full envelope before `PutEvents`; rejection is `400 InvalidEnvelope` ("secret-shaped value detected in event envelope") and the message never echoes the value. Contract `PublishRejected` carries a `secretDetected` example; unit-test hook added. |
| TM-04 | minor | **RESOLVED** | API throttling | Security and IAM › Stage throttle: the event-hub HTTP API applies the identity-access throttle explicitly — `rateLimit: 100`, `burstLimit: 50`. |
| TM-05 | minor | **RESOLVED** | envelope/query size bounds | Validation rule 0 bounds the body (≤250 KB), `subject` (≤512) and query values (≤256 / whole query ≤2048) → `400 InvalidEnvelope`/`InvalidQuery`; PutEvents parameter-validation rejections (`InvalidParameterException`/`ValidationException`) map to `400 InvalidEnvelope` while throttle/timeout stay `503`. Contract documents the bounds (`subject` maxLength 512, query description) and the Error model lists all three cases. |
| TM-06 | minor | **RESOLVED** | sweeper stuck-row loop | Hub-owned `event_sweep_state` table (migration `0006_event_sweep_state.sql`) tracks attempts; after 5 consecutive failures the row is `quarantined` and excluded from the eligibility query via `NOT EXISTS` — closing the LIMIT-100 starvation — with a CloudWatch alarm on `PublishFailures` (threshold ≥1 over 5 min). Success clears the state row; unit-test hook added. Security note: `outbox_table` values are CDK-maintained and regex-validated (D9), `last_error` is truncated and never carries payload or secrets. |
| TM-07 | minor | **RESOLVED** | dedupe TTL and shared-table scope | Both limitations recorded in Data model › "Dedupe limitations (threat-model TM-07, recorded acceptance)": (1) 7-day TTL vs 14-day DLQ retention → operational rule **redrive within 7 days**, later redrive possible but dedupe protection lost (accepted; production would align TTL or make effects idempotent); (2) shared table, no per-key IAM scoping → compromised consumer could clear another's claims (accepted for showcase; per-consumer sharding is the later hardening). |
| TM-08 | minor | **RESOLVED** | audit coverage | Recorded in Security and IAM › "Audit coverage and limitations (threat-model TM-08, recorded acceptance)": (1) redrive audit append-only by convention (insert-only DSQL user is a later hardening item); (2) publish is log-only — acceptable **because D10 binds caller identity to the claimed source component**, so log attribution is to a credentialed client; a lightweight publish-audit table is the additive fix if the cockpit needs it. |

### Accepted risks (recorded, no action)

- In-flight messages discarded on unregister (explicit operator action; documented trade-off).
- `listHub` / `listDeadLetter` are operator-global (no per-consumer scoping) — intended cockpit surface.
- Token revocation window ≤ 60 min (inherited from identity-access).
- `GALAXY_POLICY_FORCE_FAIL` test toggle — availability-only, never set in deployed env.
- EventBridge/SQS/Lambda quotas are far above showcase volumes.
- Real-IAM verification depends on the mandated real-AWS integration checks (m-0015 lesson) — carried into the plan as a task requirement.

## 6. Verdict

**PASS (rework verification).** All eight findings are verified closed against the
reworked design (D1–D10) and the updated contracts:

- **TM-01 (major):** D10 binds each publishing M2M client to its source component via
  the Cedar decision context; blanket Client grant rejected; unbound source fails closed
  with 403; demo publishes only as `urn:galaxy:demo`.
- **TM-02 (major):** the demo-publisher trigger contradiction is resolved — IAM-
  authenticated `aws lambda invoke`, and no function URL / HTTP route for any of the
  three internal Lambdas, asserted by a build-verification item.
- **TM-03…TM-08 (minors):** boundary secrets guard (rule 6 + contract example), stage
  throttle (100/50), size bounds + PutEvents-rejection → 400, sweeper quarantine +
  alarm via `event_sweep_state` (0006) closing the starvation, dedupe TTL/scope
  limitations recorded with the 7-day redrive rule, and audit limitations recorded with
  the D10 justification for log-only publish.

Internal consistency re-checked and unchanged: the `orderid` scope rule (required only
on order-scoped events, `type`-name heuristic, board m-0025 ruling), D8
(`GalaxyIdentity::Action` namespace), and D9 (component-prefixed outbox tables,
regex-validated `GALAXY_OUTBOX_TABLES`) all still hold; the new `event_sweep_state`
table respects DSQL rules (typed PK columns, `CREATE INDEX ASYNC`, one DDL per file).
The core controls — fail-closed Cedar, pinned query grammar, regex-pinned identifiers,
SSRF-free callback model, ownership-tagged retirement, idempotent redrive with audit,
and the real-AWS verification mandate — remain sound.

```handoff
status: PASS
change: add-event-hub
stage: threat-model
agent: security-reviewer
summary: Rework verification complete — all 8 findings (TM-01..TM-08) are verified closed against the reworked design (D1-D10) and updated contracts. TM-01 (major): D10 binds each publishing M2M client to its source component via the Cedar decision context, blanket Client grant rejected, unbound source fails closed 403, demo publishes only as urn:galaxy:demo. TM-02 (major): demo-publisher trigger contradiction resolved — IAM-authenticated lambda invoke, no function URL/HTTP route for any of the three internal Lambdas, asserted by a build-verification item. TM-03..TM-08 (minors): boundary secrets guard (rule 6 + contract example), stage throttle 100/50, size bounds + PutEvents-rejection→400, sweeper quarantine+alarm via event_sweep_state (0006) closing the LIMIT-100 starvation, dedupe TTL/scope limitations recorded with the 7-day redrive rule, and audit limitations recorded with the D10 justification for log-only publish. Internal consistency re-checked: orderid scope rule, D8 GalaxyIdentity::Action namespace, and D9 prefixed outbox tables all unchanged and sound.
artifacts:
  - openspec/changes/add-event-hub/factory/threat-model.md
issues: []
questions:
next: factory
```